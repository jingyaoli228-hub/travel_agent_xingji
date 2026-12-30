"""Planner Agent: turns the confirmed requirement + selected experiences +
research result into a day-by-day `Itinerary`.

Stage-2: Hierarchical Planner, three explicit stages:
  1. Region Planning   (`_plan_regions`)      -- which days go to which region.
  2. Experience Planning (`_partition_by_region` + the day-building loop) --
     a type-balanced daily mix (culture/nature/shopping/food/rest) drawn from
     that day's region-scoped pool.
  3. Timeline Planning (`_build_day`)         -- minute-by-minute schedule,
     every transition backed by the real `calculate_route` tool.

Also new: `check_feasibility`, called before any of the above. If the
selected pool is too thin for the trip length, the Planner refuses to
hard-generate a threadbare itinerary -- it returns `PlanFeasibility(status=
"insufficient", ...)` instead, and the graph loops back to the Research
Orchestrator for a targeted expansion (see `graph/nodes.py`).

The day-by-day scheduling algorithm itself stays deterministic (letting the
Reviewer's hard rule checks and the demo stay reliable); the LLM, when
configured, is used only to rewrite each item's `reason` into a more natural
sentence grounded in the real place data gathered by Research -- never to
invent times, costs or routes.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from travel_agent.config.llm import get_llm
from travel_agent.prompts_loader import load_prompt
from travel_agent.schemas.itinerary import DayPlan, Itinerary, ItineraryItem, PlanFeasibility
from travel_agent.schemas.research_result import ResearchResult
from travel_agent.schemas.travel_requirement import TravelRequirement
from travel_agent.tool_runtime import get_tool_manager
from travel_agent.tools.amap_routes import calculate_route
from travel_agent.utils.logging import get_logger

_logger = get_logger("travel_agent.agents.planner")

_MODE_LABELS = {"WALK": "步行", "TRANSIT": "公共交通", "DRIVE": "驾车"}
_INTEREST_TO_TYPE = {"购物": "shopping", "美食": "food", "人文": "culture", "自然": "nature", "摄影": "photography"}


def _place_fields(experience: Dict[str, Any]) -> Dict[str, Any]:
    """Keep provider identity and GCJ-02 coordinates through planning."""
    return {
        "place_id": experience.get("place_id"),
        "latitude": experience.get("latitude"),
        "longitude": experience.get("longitude"),
        "rating": experience.get("rating"),
        "name": experience.get("name"),
        "item_type": "restaurant" if experience.get("type") == "food" else experience.get("type"),
        "place_details_status": "VERIFIED" if experience.get("place_id") else "UNKNOWN",
    }


def _hhmm_to_minutes(hhmm: str) -> int:
    try:
        h, m = hhmm.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 8 * 60


def _minutes_to_hhmm(minutes: int) -> str:
    minutes = minutes % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _name_key(value: Any) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", str(value or "")).lower()


def _matches_required(item: dict, required_names: List[str]) -> bool:
    item_name = _name_key(item.get("name"))
    if not item_name:
        return False
    aliases = {"杭钢": "杭州钢铁"}
    for name in required_names:
        key = _name_key(name)
        expanded = aliases.get(key[:2], "") + key[2:] if key.startswith("杭钢") else key
        alias_match = key.startswith("杭钢") and "杭州钢铁" in item_name
        if key and (key in item_name or item_name in key or (expanded and expanded in item_name) or alias_match):
            return True
    return False


def _coordinate_distance_km(origin: Optional[dict], target: Optional[dict]) -> float:
    if not origin or not target or any(origin.get(key) is None or target.get(key) is None for key in ("latitude", "longitude")):
        return 0.0
    lat1, lon1 = math.radians(float(origin["latitude"])), math.radians(float(origin["longitude"]))
    lat2, lon2 = math.radians(float(target["latitude"])), math.radians(float(target["longitude"]))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def _nearest_candidate(pool: List[dict], origin: Optional[dict], max_cost_per_person: Optional[float] = None,
                      min_rating: float = 0.0) -> Optional[dict]:
    if not pool:
        return None
    if not origin or origin.get("latitude") is None or origin.get("longitude") is None:
        return None
    located = [row for row in pool if row.get("latitude") is not None and row.get("longitude") is not None
               and float(row.get("rating") or 0) >= min_rating
               and (max_cost_per_person is None or (float(row.get("cost") or 0) > 0
                                                     and float(row.get("cost") or 0) <= max_cost_per_person))]
    if not located:
        return None
    chosen = min(located, key=lambda row: _coordinate_distance_km(origin, row))
    # Meals should be walkable/local; do not silently pick a distant or unlocated fallback.
    if _coordinate_distance_km(origin, chosen) > 5:
        return None
    pool.remove(chosen)
    return chosen


_EVENING_WORDS = ("夜市", "夜游", "夜遊", "夜场", "夜場", "酒吧", "夜生活")
_PARENT_CHILDREN = {
    "故宫": ("太和殿", "珍宝馆", "钟表馆", "钟錶館"),
    "西湖": ("苏堤", "白堤", "断桥残雪", "雷峰塔景区"),
}


def _is_evening_experience(experience: dict) -> bool:
    return any(word in str(experience.get("name") or "") for word in _EVENING_WORDS)


def _collapse_subattractions(experiences: List[dict], keep_names: Optional[List[str]] = None) -> List[dict]:
    parent_names = [str(row.get("name") or "") for row in experiences]
    return [row for row in experiences if not any(
        parent in name and any(child in str(row.get("name") or "") for child in children)
        for parent, children in _PARENT_CHILDREN.items() for name in parent_names
        if name == parent or parent in name
    ) or _matches_required(row, keep_names or [])]


def _spread_required(items: List[dict], day_numbers: List[int], daily_count: int) -> Dict[int, List[dict]]:
    distributed = {day: [] for day in day_numbers}
    if not day_numbers:
        return distributed
    slots_per_day = max(1, daily_count)
    for index, item in enumerate(items):
        day_index = min(index // slots_per_day, len(day_numbers) - 1)
        distributed[day_numbers[day_index]].append(item)
    return distributed


def _route(origin: str, destination: str, mode: str) -> Dict[str, Any]:
    """Return only a route returned by AMap; never substitute another mode or 30m."""
    result = get_tool_manager().call(
        calculate_route,
        {"origin": origin, "destination": destination, "mode": mode},
        tool_name="amap_routes.calculate_route",
    )
    requested_mode = mode.upper()
    duration = float(result.get("duration_minutes") or 0) if result.get("success", False) else 0
    distance = float(result.get("distance_km") or 0) if result.get("success", False) else 0
    actual_mode = str(result.get("mode") or "").upper()
    max_kmh = {"WALK": 6, "BICYCLE": 35, "TRANSIT": 45, "DRIVE": 130}.get(requested_mode, 45)
    physically_plausible = not distance or duration >= distance / max_kmh * 60 * 0.95
    if result.get("success", False) and actual_mode == requested_mode and duration > 0 and physically_plausible:
        label = _MODE_LABELS.get(actual_mode, actual_mode)
        return {"available": True, "duration_minutes": max(1, round(duration)), "label": label}

    reason = result.get("error") or (
        f"路线时间与距离不匹配（{distance:.1f}km/{duration:.0f}min）" if result.get("success") and not physically_plausible
        else "高德未返回所选交通方式的有效路线"
    )
    _logger.warning("route unavailable (%s -> %s, %s): %s", origin, destination, requested_mode, reason)
    fallback_label = _MODE_LABELS.get(requested_mode, requested_mode)
    return {"available": False, "duration_minutes": None, "schedule_buffer_minutes": 60,
            "label": f"{fallback_label}路线待核实"}


class PlannerAgent:
    def __init__(self) -> None:
        # tier="fast": short constrained-output reason polishing -- see
        # `config/llm.py` docstring for why "deep" isn't used by default here.
        self._llm = get_llm(role="planner", tier="fast")
        self._system_prompt = load_prompt("planner_agent")

    # -- Pre-generation check: refuse to hard-generate a thin itinerary ----
    def check_feasibility(self, requirement: TravelRequirement, selected_experiences: List[dict]) -> PlanFeasibility:
        days = requirement.duration_days or 5
        daily_count = requirement.daily_attraction_count or 3
        non_food = [e for e in selected_experiences if e.get("type") != "food"]
        food = [e for e in selected_experiences if e.get("type") == "food"]
        target_non_food = max(daily_count * days, 3)
        target_food = max(days * 2, 2)

        missing_categories: List[str] = []
        if len(non_food) < target_non_food:
            present_types = {e.get("type") for e in non_food}
            wanted_types: List[str] = list(requirement.experience_preferences or [])
            wanted_types += [_INTEREST_TO_TYPE[i] for i in (requirement.interests or []) if i in _INTEREST_TO_TYPE]
            under_represented = [t for t in dict.fromkeys(wanted_types) if t not in present_types]
            missing_categories.extend(under_represented or ["experience"])
        if len(food) < target_food:
            missing_categories.append("food")

        if not missing_categories:
            return PlanFeasibility(status="sufficient")

        total_needed = target_non_food + target_food
        reason = f"活动数量不足：本次行程共需约 {total_needed} 项体验，当前仅有 {len(selected_experiences)} 项。"
        return PlanFeasibility(status="insufficient", reason=reason, missing_categories=missing_categories)

    # -- Stage 1: Region Planning ---------------------------------------
    def _plan_regions(self, requirement: TravelRequirement) -> List[Dict[str, Any]]:
        days = max(requirement.duration_days or 5, 1)
        regions: List[Optional[str]] = (
            list(requirement.region_preferences)
            if (requirement.region_split_confirmed and requirement.region_preferences)
            else [None]
        )
        n = min(len(regions), days) or 1
        regions = regions[:n]
        base, remainder = divmod(days, n)

        allocations: List[Dict[str, Any]] = []
        day_counter = 1
        for i, region in enumerate(regions):
            count = base + (1 if i < remainder else 0)
            if count <= 0:
                continue
            allocations.append({"region": region, "days": list(range(day_counter, day_counter + count))})
            day_counter += count
        return allocations

    @staticmethod
    def _partition_by_region(experiences: List[dict]) -> Dict[Optional[str], List[dict]]:
        pools: Dict[Optional[str], List[dict]] = {}
        for e in experiences:
            pools.setdefault(e.get("region"), []).append(e)
        return pools

    def _preferred_mode(self, profile_hint: Optional[Dict[str, Any]]) -> str:
        pref = str((profile_hint or {}).get("transport_preference") or "")
        if "驾车" in pref or "高效" in pref:
            return "drive"
        return "transit"

    # -- Stages 2+3: Experience Planning + Timeline Planning, per day ----
    def _next_from_pools(self, region_pool: List[dict], fallback_pool: List[dict]) -> Optional[dict]:
        if region_pool:
            return region_pool.pop(0)
        if fallback_pool:
            return fallback_pool.pop(0)
        return None

    def _build_day(
        self,
        day_number: int,
        region: Optional[str],
        requirement: TravelRequirement,
        non_food_pool: List[dict],
        non_food_fallback: List[dict],
        food_pool: List[dict],
        food_fallback: List[dict],
        transport_mode: str,
        required_pool: Optional[List[dict]] = None,
    ) -> DayPlan:
        daily_count = max(requirement.daily_attraction_count or 3, len(required_pool or []))
        wake = _hhmm_to_minutes(requirement.wake_up_time or "08:30")
        latest_return = _hhmm_to_minutes(requirement.latest_return_time or "21:30")
        arriving = day_number == 1 and requirement.arrival_time
        leaving = day_number == requirement.duration_days and requirement.departure_time
        if arriving:
            wake = max(wake, _hhmm_to_minutes(arriving) + {"飞机": 60, "火车": 30}.get(requirement.arrival_mode, 0))
        if leaving:
            latest_return = min(latest_return, _hhmm_to_minutes(leaving) - {"飞机": 180, "火车": 90}.get(requirement.departure_mode, 0))
        num_travelers = requirement.num_travelers or 1
        meal_budget_per_person = (
            requirement.budget * 0.25 / max(requirement.duration_days or 1, 1) / 2 / num_travelers
            if requirement.budget else None
        )

        items: List[ItineraryItem] = []
        current_location = "酒店"
        current_experience: Optional[dict] = None
        t = wake
        def terminal_item(point, activity, clock, minutes, reason):
            return ItineraryItem(time=clock,activity=activity,name=point.name,location=point.address or point.name,
                place_id=point.place_id,latitude=point.latitude,longitude=point.longitude,
                place_details_status="VERIFIED",source="transport",user_locked=True,
                duration_minutes=minutes,reason=reason,transport="打车" if activity=="departure" else None)
        if arriving and requirement.arrival_terminal:
            point = requirement.arrival_terminal
            buffer = 60 if point.mode=="飞机" else 30
            items.append(terminal_item(point,"arrival",arriving,buffer,
                f"{point.mode}到达 · {point.address} · 预留{buffer}分钟出站"))
            current_location = f"{point.longitude},{point.latitude}"
            current_experience = point.model_dump()

        if not arriving and t + 60 <= latest_return:
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(t), activity="breakfast", location=f"酒店/附近早餐店（第{day_number}天）", transport="步行",
                    duration_minutes=45, estimated_cost=40 * num_travelers, reason="在酒店附近简单用早餐，为一天行程做准备。",
                )
            )
            t += 45 + 15

        morning_n = math.ceil(daily_count / 2)
        afternoon_n = daily_count - morning_n

        def _add_experience(t: int, current_location: str, allow_evening: bool, deadline: int) -> Tuple[int, str]:
            nonlocal current_experience
            pools = [required_pool or [], non_food_pool, non_food_fallback]
            attempts = sum(len(pool) for pool in pools)
            deadline = min(deadline, latest_return)
            if t >= deadline:
                return t, current_location
            deferred = []
            while attempts:
                attempts -= 1
                e = None
                for pool in pools:
                    eligible = next((i for i, candidate in enumerate(pool) if allow_evening or not _is_evening_experience(candidate)), None)
                    if eligible is not None:
                        e = pool.pop(eligible)
                        break
                if e is None:
                    for origin, skipped in deferred:
                        origin.append(skipped)
                    return t, current_location
                evening_start = max(t, 17 * 60) if _is_evening_experience(e) else t
                if evening_start >= deadline:
                    deferred.append((pool, e))
                    continue
                from_terminal = bool(current_experience and current_experience.get("mode") in ("飞机","火车"))
                destination = (f"{e['longitude']},{e['latitude']}" if from_terminal and e.get("longitude") is not None
                               and e.get("latitude") is not None else e["location"])
                route = _route(current_location, destination, "DRIVE" if from_terminal else transport_mode) if current_experience else {
                    "available": False, "duration_minutes": None, "schedule_buffer_minutes": 45,
                    "label": "住宿点待确认，路线待核实",
                }
                distance_km = _coordinate_distance_km(current_experience, e) if current_experience else 0
                if not route["available"] and distance_km > 15 and not _matches_required(e, requirement.requested_places or []):
                    deferred.append((pool, e))
                    _logger.warning("skip distant attraction without a verified route (%s -> %s, %.1fkm)", current_location, e["name"], distance_km)
                    continue
                travel = route["duration_minutes"] if route["available"] else route["schedule_buffer_minutes"]
                if e.get("name") == "西江千户苗寨":
                    if leaving and not _matches_required(e, requirement.requested_places or []):
                        deferred.append((pool, e))
                        continue
                    travel = max(90, travel)
                if _is_evening_experience(e):
                    evening_start = max(t, 17 * 60 - travel)
                if evening_start + e.get("duration_minutes", 90) + travel > deadline:
                    deferred.append((pool, e))
                    continue
                t = evening_start
                break
            else:
                for origin, skipped in deferred:
                    origin.append(skipped)
                return t, current_location
            for origin, skipped in deferred:
                origin.append(skipped)

            route_duration = route["duration_minutes"] if route["available"] else None
            schedule_buffer = travel
            route_warning = None if route["available"] else "高德未返回可信路线；请核实交通，不按固定30分钟估算。"
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(t + schedule_buffer), activity="attraction", location=f"{e['name']} ({e['location']})",
                    transport=f"{route['label']} 约{route_duration}分钟" if route_duration else route["label"],
                    transport_duration_minutes=route_duration or schedule_buffer,
                    duration_minutes=e.get("duration_minutes", 90), estimated_cost=(e.get("cost") or 0) * num_travelers,
                    reason="；".join(e.get("advantages", [])[:2]) or f"符合您的兴趣偏好（{e.get('type', '')}）。",
                    conflict_reason=route_warning,
                    region=e.get("region") or region,
                    **_place_fields(e),
                )
            )
            current_experience = e
            return t + e.get("duration_minutes", 90) + schedule_buffer, e["location"]

        for _ in range(morning_n):
            long_visit = any(pool and pool[0].get("name") == "西江千户苗寨" for pool in (required_pool, non_food_pool, non_food_fallback))
            t, current_location = _add_experience(t, current_location, allow_evening=False, deadline=latest_return if leaving or long_visit else 12 * 60 + 30)

        if t <= 780 and max(t, 660) + 75 <= latest_return:
            lunch_t = max(min(t, 13 * 60), 11 * 60)
            meal = _nearest_candidate(food_pool if food_pool else food_fallback, current_experience,
                                      meal_budget_per_person, min_rating=4.2)
            route = _route(current_location, meal["location"], transport_mode) if meal else None
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(lunch_t), activity="lunch", location=meal["name"] if meal else "午餐待定",
                    transport=f"{route['label']} 约{route['duration_minutes']}分钟" if route else None, duration_minutes=75,
                    transport_duration_minutes=route["duration_minutes"] if route else None,
                    estimated_cost=(meal.get("cost") or 0) * num_travelers if meal else 0,
                    reason=("；".join(meal.get("advantages", [])[:2]) or "附近评分达标且符合餐饮预算的餐厅。") if meal else "附近暂无评分不低于4.2、价格有记录且符合预算的餐厅，暂留空位，不安排远点或未核价餐厅。",
                    **(_place_fields(meal) if meal else {"name": "午餐待定", "item_type": "restaurant", "place_details_status": "UNKNOWN"}),
                )
            )
            t = lunch_t + 75 + 15
            if meal:
                current_location = meal.get("location", current_location)
                current_experience = meal

        for _ in range(max(afternoon_n, daily_count - sum(i.activity == "attraction" for i in items))):
            t, current_location = _add_experience(t, current_location, allow_evening=True, deadline=18 * 60 + 30)

        if t <= 1140 and max(t, 1050) + 90 <= latest_return:
            dinner_t = max(min(t, 19 * 60), 17 * 60 + 30)
            meal = _nearest_candidate(food_pool if food_pool else food_fallback, current_experience,
                                      meal_budget_per_person, min_rating=4.2)
            route = _route(current_location, meal["location"], transport_mode) if meal else None
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(dinner_t), activity="dinner", location=meal["name"] if meal else "晚餐待定",
                    transport=f"{route['label']} 约{route['duration_minutes']}分钟" if route else None, duration_minutes=90,
                    transport_duration_minutes=route["duration_minutes"] if route else None,
                    estimated_cost=(meal.get("cost") or 0) * num_travelers if meal else 0,
                    reason=("；".join(meal.get("advantages", [])[:2]) or "附近评分达标且符合餐饮预算的餐厅，结束一天行程。") if meal else "附近暂无评分不低于4.2、价格有记录且符合预算的餐厅，暂留空位，不安排远点或未核价餐厅。",
                    **(_place_fields(meal) if meal else {"name": "晚餐待定", "item_type": "restaurant", "place_details_status": "UNKNOWN"}),
                )
            )
            t = dinner_t + 90
            if meal:
                current_location = meal.get("location", current_location)

        if "购物" in (requirement.interests or []) and t + 60 <= latest_return:
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(t), activity="shopping", location=f"{requirement.destination}商业区",
                    transport="步行/地铁", duration_minutes=min(90, latest_return - t), estimated_cost=0,
                    reason="您偏好购物，安排晚间自由购物时间。",
                )
            )
            t += min(90, latest_return - t)

        if not leaving and t + 30 <= latest_return:
            items.append(
                ItineraryItem(
                    time=_minutes_to_hhmm(min(t, latest_return)), activity="return_to_hotel", location="酒店",
                    transport="地铁/出租车", duration_minutes=30, estimated_cost=0, reason="返回酒店休息。",
                )
            )

        if leaving and requirement.departure_terminal:
            point = requirement.departure_terminal
            reserve = 120 if point.mode == "飞机" else 45
            deadline = max(0,_hhmm_to_minutes(leaving)-reserve)
            travel = None
            while items:
                last = next((i for i in reversed(items) if i.latitude is not None and i.longitude is not None),None)
                if not last:
                    break
                route = _route(f"{last.longitude},{last.latitude}",f"{point.longitude},{point.latitude}","DRIVE")
                travel = route.get("duration_minutes")
                if not travel:
                    break
                limit = min(latest_return,deadline-travel)
                if _hhmm_to_minutes(items[-1].time)+items[-1].duration_minutes <= limit:
                    latest_return = max(0,limit)
                    break
                if items[-1].user_locked or _matches_required({"name":items[-1].name or items[-1].location},requirement.requested_places or []):
                    break
                items.pop()
                travel = None
            end = terminal_item(point,"departure",_minutes_to_hhmm(deadline),reserve,
                f"{point.mode} · {leaving}{'起飞' if point.mode=='飞机' else '发车'} · {point.address} · 提前{reserve}分钟到达")
            end.transport_duration_minutes = travel
            if items and travel and _hhmm_to_minutes(items[-1].time)+items[-1].duration_minutes+travel > deadline:
                end.conflict_reason = "赶往站点时间不足，请提前出发或缩短游玩"
            items.append(end)
        for item in items:
            if item.region is None:
                item.region = region
            if item.city is None:
                from travel_agent.place_policy import city_scope
                item.city = city_scope(region) or requirement.destination

        from travel_agent.place_policy import city_scope
        return DayPlan(day_number=day_number, items=items, city=city_scope(region) or requirement.destination,
                       departure_cutoff=_minutes_to_hhmm(max(0, latest_return)) if leaving else None,
                       accommodation=None if leaving else "hotel")

    # -- Stage-3: rebuild only specific days, copying the rest verbatim -----
    def _rebuild_days(
        self,
        requirement: TravelRequirement,
        previous_itinerary: Itinerary,
        selected_experiences: List[dict],
        target_days: List[int],
        profile_hint: Optional[Dict[str, Any]] = None,
        region_overrides: Optional[Dict[int, Optional[str]]] = None,
    ) -> Itinerary:
        target_set = set(target_days)

        # Never re-place something already scheduled on an untouched day.
        already_used = set()
        previously_scheduled_anywhere = set()
        for day in previous_itinerary.days:
            for item in day.items:
                if item.activity in ("attraction", "lunch", "dinner"):
                    previously_scheduled_anywhere.add(item.location.split(" (")[0])
                    if day.day_number not in target_set:
                        already_used.add(item.location.split(" (")[0])

        non_food_all = _collapse_subattractions(
            [e for e in selected_experiences if e.get("type") != "food" and e.get("name") not in already_used],
            requirement.requested_places or [],
        )
        food_all = [e for e in selected_experiences if e.get("type") == "food" and e.get("name") not in already_used]
        required_pool = [e for e in non_food_all if _matches_required(e, requirement.requested_places or [])]
        non_food_all = [e for e in non_food_all if e not in required_pool]

        # Brand-new candidates (never scheduled anywhere in the previous
        # itinerary -- e.g. what Research just added because the user asked
        # for more of some category) go to the front of the pool, ahead of
        # previously-scheduled-but-now-freed-up items. Otherwise a stale FIFO
        # ordering can silently favor old leftovers and never actually place
        # the new thing the user asked for.
        def _new_first(e: dict) -> int:
            return 0 if e.get("name") not in previously_scheduled_anywhere else 1

        non_food_all.sort(key=_new_first)
        food_all.sort(key=_new_first)

        non_food_pools = self._partition_by_region(non_food_all)
        food_pools = self._partition_by_region(food_all)
        non_food_fallback = non_food_pools.pop(None, [])
        food_fallback = food_pools.pop(None, [])
        transport_mode = self._preferred_mode(profile_hint)

        region_by_day: Dict[int, Optional[str]] = {}
        for allocation in self._plan_regions(requirement):
            for day_num in allocation["days"]:
                region_by_day[day_num] = allocation["region"]
        if not requirement.region_split_confirmed and non_food_pools:
            discovered_regions = list(non_food_pools)
            for day_num in range(1, (requirement.duration_days or 1) + 1):
                region_by_day[day_num] = discovered_regions[(day_num - 1) % len(discovered_regions)]
        if region_overrides:
            # Per-day override wins over the global split -- and, critically,
            # `requirement.region_preferences` itself is never touched, so a
            # later full replan isn't polluted by this one-off swap.
            region_by_day.update(region_overrides)

        required_by_day = _spread_required(required_pool, sorted(target_set), requirement.daily_attraction_count or 3)

        rebuilt_days: List[DayPlan] = []
        for day in previous_itinerary.days:
            if day.day_number not in target_set:
                rebuilt_days.append(day)
                continue
            region = region_by_day.get(day.day_number)
            rebuilt_days.append(
                self._build_day(
                    day.day_number, region, requirement,
                    non_food_pools.get(region, []), non_food_fallback,
                    food_pools.get(region, []), food_fallback, transport_mode,
                    required_by_day.get(day.day_number, []),
                )
            )
        return Itinerary(days=sorted(rebuilt_days, key=lambda d: d.day_number))

    def run_partial(
        self,
        requirement: TravelRequirement,
        previous_itinerary: Itinerary,
        research: ResearchResult,
        selected: Dict[str, List[dict]],
        target_days: List[int],
        target_time_periods: Optional[List[str]] = None,
        profile_hint: Optional[Dict[str, Any]] = None,
        region_overrides: Optional[Dict[int, Optional[str]]] = None,
    ) -> Itinerary:
        """Design doc XIII/XIV: rebuild ONLY `target_days`, copying every
        other day verbatim from `previous_itinerary` -- this is what makes
        "其他天不要动" an actual guarantee rather than a promise in the reply
        text. Day-level granularity: `target_time_periods` is accepted and
        recorded by the caller (execution_planner/aggregator) for a future
        refinement into within-day segment preservation, but this pass
        rebuilds the whole target day.

        `region_overrides` (Round-5): `{day_number: region_name}` -- pins a
        specific rebuilt day to a specific region (e.g. a mid-trip "replace
        Ubud with Nusa Penida" swap) without touching
        `requirement.region_preferences`, the global/persisted split. See
        `_rebuild_days`."""
        from travel_agent.place_policy import permitted
        selected_experiences = [e for e in (selected or {}).get("experiences", []) if permitted(requirement, e)]
        itinerary = self._rebuild_days(
            requirement, previous_itinerary, selected_experiences, target_days, profile_hint,
            region_overrides=region_overrides,
        )
        if self._llm is not None:
            self._refine_reasons_with_llm(itinerary)
        return itinerary

    # -- Public API -------------------------------------------------------
    def run(
        self,
        requirement: TravelRequirement,
        selected: Dict[str, List[dict]],
        research: ResearchResult,
        revision_instruction: Optional[List[str]] = None,
        rule_issues: Optional[List[str]] = None,
        loop_count: int = 0,
        profile_hint: Optional[Dict[str, Any]] = None,
        previous_itinerary: Optional[Itinerary] = None,
    ) -> Tuple[Itinerary, PlanFeasibility]:
        """Returns `(itinerary, feasibility)`. The itinerary is *always* built
        (even when `feasibility.status == "insufficient"`) so a graph that has
        exhausted its expansion-loop budget can still fall back to a
        best-effort plan instead of stalling; the caller decides whether to
        use it immediately or loop back to Research first.

        Stage-3: when `previous_itinerary` is given (a reviewer-loop revision)
        and the Rule Validator's `rule_issues` are all traceable to specific
        days (they're prefixed "第N天 ..."), and nothing here requires a
        budget-wide re-sort (which touches every day's cost), only THOSE days
        get rebuilt on top of the previous plan. Without this, every review
        loop reconstructed the whole trip from the same original pool with
        the same static heuristics, so loop 2/3 typically reproduced loop 1's
        output near-verbatim instead of actually improving on it.
        """
        from travel_agent.place_policy import permitted
        selected_experiences = [e for e in (selected or {}).get("experiences", []) if permitted(requirement, e)]
        feasibility = self.check_feasibility(requirement, selected_experiences)

        instructions_text = " ".join(revision_instruction or [])
        prefer_cheap = any(k in instructions_text for k in ["超预算", "预算", "budget"])
        reorder_by_location = any(k in instructions_text for k in ["路程", "路线效率", "路线"])
        if any(k in instructions_text for k in ["景点数量", "过于疲劳", "疲劳", "时间不足", "冲突"]):
            requirement = requirement.model_copy(update={"daily_attraction_count": max(1, (requirement.daily_attraction_count or 3) - 1)})

        day_numbers = sorted({int(m) for m in re.findall(r"第(\d+)天", " ".join(rule_issues or []))})
        if previous_itinerary is not None and day_numbers and not prefer_cheap:
            itinerary = self._rebuild_days(requirement, previous_itinerary, selected_experiences, day_numbers, profile_hint)
            if self._llm is not None:
                self._refine_reasons_with_llm(itinerary)
            return itinerary, feasibility

        non_food_all = _collapse_subattractions(
            [e for e in selected_experiences if e.get("type") != "food"], requirement.requested_places or []
        )
        food_all = [e for e in selected_experiences if e.get("type") == "food"]
        required_pool = [e for e in non_food_all if _matches_required(e, requirement.requested_places or [])]
        non_food_all = [e for e in non_food_all if e not in required_pool]
        if prefer_cheap:
            non_food_all.sort(key=lambda e: e.get("cost") or 0)
            food_all.sort(key=lambda e: e.get("cost") or 0)
        if reorder_by_location:
            non_food_all.sort(key=lambda e: e.get("location", ""))

        non_food_pools = self._partition_by_region(non_food_all)
        food_pools = self._partition_by_region(food_all)
        non_food_fallback = non_food_pools.pop(None, [])
        food_fallback = food_pools.pop(None, [])
        transport_mode = self._preferred_mode(profile_hint)

        region_allocations = self._plan_regions(requirement)
        if not requirement.region_split_confirmed and non_food_pools:
            discovered_regions = list(non_food_pools)
            region_allocations = [
                {"region": discovered_regions[(day_num - 1) % len(discovered_regions)], "days": [day_num]}
                for day_num in range(1, (requirement.duration_days or 1) + 1)
            ]
        required_by_day = _spread_required(
            required_pool,
            list(range(1, (requirement.duration_days or 1) + 1)),
            requirement.daily_attraction_count or 3,
        )
        day_plans: List[DayPlan] = []
        if not requirement.region_split_confirmed:
            for key in list(non_food_pools):
                if key not in {a["region"] for a in region_allocations}:
                    non_food_fallback.extend(non_food_pools.pop(key))
        for allocation in region_allocations:
            region = allocation["region"]
            region_non_food = non_food_pools.get(region, [])
            from travel_agent.place_policy import landmark_rank
            region_non_food.sort(key=lambda row: landmark_rank(row.get("name")))
            reserve = None
            if requirement.departure_time and requirement.duration_days in allocation["days"] and len(allocation["days"]) > 1:
                # Preserve a short daytime visit for the departure morning.
                options = [e for e in region_non_food if not _is_evening_experience(e)
                           and e.get("duration_minutes", 90) <= 120 and e.get("name") != "西江千户苗寨"]
                if len(region_non_food) > 1 and options:
                    reserve = next((e for e in options if e.get("name") == "下司古镇"), options[-1])
                    region_non_food.remove(reserve)
            region_food = food_pools.get(region, [])
            for day_num in allocation["days"]:
                if reserve and day_num == requirement.duration_days:
                    region_non_food.insert(0, reserve)
                remaining = sum(day_num <= n for a in region_allocations if a["region"] == region for n in a["days"])
                days_left = (requirement.duration_days or 1) - day_num + 1
                if days_left > 1:
                    quota = math.ceil(len(region_non_food) / remaining) + math.ceil(len(non_food_fallback) / days_left)
                    day_req = requirement.model_copy(update={"daily_attraction_count": max(1, min(quota, requirement.daily_attraction_count or 3))})
                else:
                    day_req = requirement
                day_plans.append(
                    self._build_day(
                        day_num, region, day_req, region_non_food, non_food_fallback,
                        region_food, food_fallback, transport_mode,
                        required_by_day.get(day_num, []),
                    )
                )

        itinerary = Itinerary(days=sorted(day_plans, key=lambda d: d.day_number))
        if self._llm is not None:
            self._refine_reasons_with_llm(itinerary)
        return itinerary, feasibility

    def _refine_reasons_with_llm(self, itinerary: Itinerary) -> None:
        """Rewrite attraction/meal `reason` text into a natural sentence via LLM.

        Grounded strictly in the item's own (real) name/location/existing
        reason text -- never introduces new facts, times or costs. On any
        failure the original rule-based reasons are left untouched.
        """
        targets = [item for day in itinerary.days for item in day.items if item.activity in ("attraction", "lunch", "dinner")]
        if not targets:
            return

        payload = [{"index": i, "activity": t.activity, "location": t.location, "notes": t.reason} for i, t in enumerate(targets)]
        messages = []
        if self._system_prompt:
            messages.append(("system", self._system_prompt))
        messages.append((
            "human",
            "请把下面每一项行程的 notes 改写成一句更自然的中文推荐理由（不超过40字），"
            "只能使用给定的 location/notes 信息，不要编造新的事实、价格或时间。"
            '严格以 JSON 数组返回，形如 [{"index":0,"reason":"..."}, ...]，不要输出其他文字。\n'
            f"{json.dumps(payload, ensure_ascii=False)}",
        ))

        try:
            resp = self._llm.invoke(messages)
            content = (resp.content or "").strip()
            if content.startswith("```"):
                content = content.strip("`")
                content = content.split("\n", 1)[-1] if "\n" in content else content
            refined = json.loads(content)
            reason_by_index = {r["index"]: r["reason"] for r in refined if "index" in r and r.get("reason")}
            for i, item in enumerate(targets):
                if i in reason_by_index:
                    item.reason = reason_by_index[i]
        except Exception as exc:  # noqa: BLE001 - keep rule-based reasons on any failure
            _logger.warning("LLM reason refinement failed, keeping rule-based text: %s", exc)
