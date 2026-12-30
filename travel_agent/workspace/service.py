"""Optimistically locked day patches, route fallback, and hotel selection."""

from __future__ import annotations

import copy
import math
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Optional
from uuid import uuid4

from travel_agent.evaluation.constraint_validator import ConstraintValidator
from travel_agent.evaluation.tripcraft_metric_evaluator import TripCraftMetricEvaluator
from travel_agent.persistence import database
from travel_agent.schemas.constraints import TravelConstraintSet
from travel_agent.schemas.itinerary import DayPlan, Itinerary, ItineraryItem
from travel_agent.schemas.workspace import HotelCandidate, RouteSegment, WorkspaceState
from travel_agent.tools.amap_places import get_place_details, search_places
from travel_agent.tools.amap_routes import calculate_route


class PlanVersionConflict(Exception):
    pass


class WorkspaceNotFound(Exception):
    pass


class PlaceRejected(Exception):
    pass


class TTLCache:
    def __init__(self) -> None:
        self._values: dict[str, tuple[float, Any]] = {}

    def get_or_set(self, key: str, ttl: int, loader: Callable[[], Any]) -> Any:
        now = time.time()
        cached = self._values.get(key)
        if cached and cached[0] > now:
            return copy.deepcopy(cached[1])
        value = loader()
        if isinstance(value,dict) and value.get("success") is False:
            return value
        self._values[key] = (now + ttl, copy.deepcopy(value))
        return value


class WorkspaceService:
    PLACE_DETAILS_TTL = 7 * 86400
    HOTEL_SEARCH_TTL = 12 * 3600
    POI_SEARCH_TTL = 3 * 3600
    ROUTE_TTL = 15 * 60
    BUDGET_HOTELS = ("布丁", "如家", "汉庭", "7天", "速8", "格林豪泰", "海友", "尚客优", "OYO", "锦江之星", "城市便捷", "宾馆", "精品酒店", "旅馆", "客栈", "民宿")
    LUXURY_HOTELS = ("丽思卡尔顿", "瑞吉", "柏悦", "四季", "文华东方", "华尔道夫", "安缦", "瑰丽", "半岛", "宝格丽", "艾迪逊", "JW万豪", "W酒店")
    UPSCALE_HOTELS = LUXURY_HOTELS + ("万豪", "希尔顿", "凯悦", "洲际", "喜来登", "香格里拉", "康莱德", "威斯汀", "艾美", "君悦", "英迪格", "日航", "皇冠假日")

    def discover_stays_and_dining(self, city: str, kind: str, tier: str = "mid", keyword: str = "", *, report_failure: bool = False) -> list[dict[str, Any]]:
        if kind not in {"hotel", "restaurant"} or not city.strip():
            return []
        if kind == "hotel":
            terms = [keyword] if keyword else (["五星级酒店"] if tier in {"upscale", "luxury"} else ["酒店"])
            place_type = "lodging"
        else:
            terms, place_type = [keyword or "本地菜"], "restaurant"
        seen, candidates = set(), []
        for term in dict.fromkeys(terms):
            def load_matches(term=term):
                matches = self.place_search_provider(query=term, location=city, place_type=place_type, limit=20)
                if matches and all(row.get("success") is False for row in matches):
                    # Never cache a provider outage as a three-hour empty search.
                    raise PlaceRejected("地点搜索服务暂不可用，请稍后重试")
                return matches

            try:
                rows = self._cache.get_or_set(f"discover-v2:{kind}:{city}:{term}", self.POI_SEARCH_TTL, load_matches)
            except PlaceRejected:
                if report_failure:
                    raise
                continue
            for row in rows:
                name = str(row.get("name") or "")
                place_id = row.get("place_id")
                point = row.get("location") or {}
                if not place_id or place_id in seen or point.get("lat") is None or point.get("lng") is None:
                    continue
                if kind == "hotel" and not keyword:
                    if any(bad.casefold() in name.casefold() for bad in self.BUDGET_HOTELS) and tier in {"upscale", "luxury"}:
                        continue
                    if tier == "luxury" and not any(brand.casefold() in name.casefold() for brand in self.LUXURY_HOTELS):
                        continue
                    if tier == "luxury" and ("JW万豪酒店" not in name and "丽思卡尔顿" not in name and
                            "四季酒店" not in name and "法云安缦" not in name and city.removesuffix("市") not in name):
                        continue
                    if tier == "upscale" and not any(brand.casefold() in name.casefold() for brand in self.UPSCALE_HOTELS):
                        continue
                seen.add(place_id)
                candidates.append(row if kind == "restaurant" else {**row, "price_verified": False, "price_note": "实时房价待核实"})
        if kind == "restaurant":
            return sorted(candidates, key=lambda row: -float(row.get("rating") or 0))[:12]
        return sorted(candidates, key=lambda row: (
            not any(b in str(row.get("name") or "") for b in ("JW万豪酒店", "丽思卡尔顿", "四季酒店", "法云安缦", "柏悦酒店")),
            "万枫" in str(row.get("name") or "") or "行政公寓" in str(row.get("name") or ""),
            -float(row.get("rating") or 0),
        ))[:12]

    def __init__(self) -> None:
        self._states: dict[str, WorkspaceState] = {}
        self._lock = threading.RLock()
        self._refreshing: set[str] = set()
        self._cache = TTLCache()
        self.place_details_provider: Callable[[str], dict[str, Any]] = lambda place_id: get_place_details.invoke({"place_id": place_id})
        self.place_search_provider: Callable[..., list[dict[str, Any]]] = lambda **kwargs: search_places.invoke(kwargs)
        self.route_provider: Callable[..., dict[str, Any]] = lambda **kwargs: calculate_route.invoke(kwargs)

    def seed(self, trip_id: str, days: list[dict[str, Any]] | list[DayPlan], version: int = 1) -> WorkspaceState:
        parsed = [day if isinstance(day, DayPlan) else DayPlan(**day) for day in days]
        for day in parsed:
            day.day_id = day.day_id or f"day_{day.day_number}"
        with self._lock:
            state = WorkspaceState(trip_id=trip_id, plan_version=version, days=parsed)
            if database.enabled():
                state = WorkspaceState(**database.create_workspace(trip_id, version, state.model_dump(mode="json")))
            else:
                self._states[trip_id] = state
            return copy.deepcopy(state)

    def apply_chat_plan(self, trip_id: str, days: list[dict[str, Any]], expected_version=None) -> WorkspaceState:
        with self._lock:
            try:
                state = self.get(trip_id)
            except WorkspaceNotFound:
                if expected_version is not None:
                    raise
                return self.seed(trip_id, days)
            if expected_version is not None and state.plan_version != expected_version:
                raise PlanVersionConflict("行程已变化，请刷新后重试")
            parsed = [DayPlan(**day) for day in days]
            for day in parsed:
                day.day_id = day.day_id or f"day_{day.day_number}"
            if [d.model_dump() for d in parsed] == [d.model_dump() for d in state.days]:
                return state
            version = state.plan_version
            self._append_history(state, "AI 对话调整行程", [])
            state.days = parsed
            state.route_segments_by_day.clear()
            state.pending_patches.clear()
            state.plan_version += 1
            self._save(state, version)
            return copy.deepcopy(state)

    def get(self, trip_id: str) -> WorkspaceState:
        with self._lock:
            if database.enabled():
                raw = database.load_workspace(trip_id)
                if raw is None:
                    raise WorkspaceNotFound(trip_id)
                return WorkspaceState(**raw)
            if trip_id not in self._states:
                raise WorkspaceNotFound(trip_id)
            return copy.deepcopy(self._states[trip_id])

    def _save(self, state: WorkspaceState, expected_version: int) -> None:
        if database.enabled():
            if not database.save_workspace(
                state.trip_id, expected_version, state.model_dump(mode="json")
            ):
                raise PlanVersionConflict("workspace was updated concurrently")
        else:
            self._states[state.trip_id] = state

    def day(self, trip_id: str, day_id: str) -> DayPlan:
        state = self.get(trip_id)
        return copy.deepcopy(self._find_day(state, day_id))

    def ensure_geodata(self, trip_id: str) -> WorkspaceState:
        """Backfill legacy itinerary nodes with map identity and GCJ-02 points.

        New plans carry these fields from Research. This read-time migration
        keeps older persisted plans usable without changing their plan version.
        """
        with self._lock:
            state = self.get(trip_id)
            changed = False
            for day in state.days:
                day_changed = False
                for item in day.items:
                    if self._unresolved_location(item):
                        if item.latitude is not None or item.longitude is not None or item.place_id:
                            item.latitude = item.longitude = None
                            item.place_id = None
                            item.place_details_status = "UNKNOWN"
                            changed = day_changed = True
                        continue
                    if item.latitude is not None and item.longitude is not None:
                        continue
                    details: dict[str, Any] = {}
                    if item.place_id:
                        try:
                            details = self.place_details(item.place_id)
                        except PlaceRejected:
                            details = {}
                    if not details:
                        query = item.name or item.location.split(" (")[0]
                        rows = self.place_search_provider(query=query, location=day.city or item.city, limit=1)
                        row = next((candidate for candidate in rows if candidate.get("success", True)), None)
                        if row:
                            point = row.get("location") or {}
                            details = {
                                "place_id": row.get("place_id"), "name": row.get("name"),
                                "latitude": point.get("lat"), "longitude": point.get("lng"),
                                "rating": row.get("rating"),
                            }
                    latitude, longitude = details.get("latitude"), details.get("longitude")
                    if latitude is None or longitude is None:
                        continue
                    item.latitude, item.longitude = float(latitude), float(longitude)
                    item.place_id = item.place_id or details.get("place_id")
                    item.name = item.name or details.get("name") or item.location.split(" (")[0]
                    item.rating = item.rating if item.rating is not None else details.get("rating")
                    item.place_details_status = "VERIFIED"
                    changed = day_changed = True
                if day_changed:
                    state.route_segments_by_day.pop(day.day_id or f"day_{day.day_number}", None)
            if changed:
                self._save(state, state.plan_version)
            return copy.deepcopy(state)

    def list_trip_ids(self) -> list[str]:
        with self._lock:
            return list(self._states)

    def delete(self, trip_id: str) -> None:
        with self._lock:
            self._states.pop(trip_id, None)
            if database.enabled():
                database.delete_trip_records(trip_id)

    def clone(self, trip_id: str, new_trip_id: str, start_date: Optional[str] = None) -> WorkspaceState:
        with self._lock:
            source = self.get(trip_id)
            days = [day.model_copy(deep=True) for day in source.days]
            if days and start_date:
                from datetime import date, timedelta

                target = date.fromisoformat(start_date)
                dated = [date.fromisoformat(day.date) for day in days if day.date]
                original = min(dated) if dated else target
                for day in days:
                    offset = (date.fromisoformat(day.date) - original).days if day.date else day.day_number - 1
                    day.date = (target + timedelta(days=offset)).isoformat()
            return self.seed(new_trip_id, [day.model_dump() for day in days], version=1)

    def autocomplete(self, query: str, city: str, latitude: Optional[float] = None, longitude: Optional[float] = None, radius_meters: int = 20000) -> list[dict[str, Any]]:
        if not query.strip() or not city.strip():
            return []
        try:
            anchor = (float(latitude), float(longitude)) if latitude is not None and longitude is not None else None
            if anchor and (not -90 <= anchor[0] <= 90 or not -180 <= anchor[1] <= 180):
                anchor = None
        except (TypeError, ValueError):
            anchor = None
        key = f"poi:{city}:{query}:{latitude}:{longitude}:{radius_meters}"
        rows = self._cache.get_or_set(key, self.POI_SEARCH_TTL, lambda: self.place_search_provider(query=query, location=city, limit=10))
        # Server-side city/region guard: global name-only results are excluded.
        candidates = [copy.deepcopy(row) for row in rows if row.get("success", True) and row.get("place_id") and city.casefold() in (row.get("address") or city).casefold()]
        if anchor:
            for row in candidates:
                point = row.get("location") or {}
                try:
                    lat, lng = float(point["lat"]), float(point["lng"])
                    if not -90 <= lat <= 90 or not -180 <= lng <= 180:
                        raise ValueError("out-of-range POI location")
                    lat1, lat2 = math.radians(anchor[0]), math.radians(lat)
                    dlat, dlng = lat2 - lat1, math.radians(lng - anchor[1])
                    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
                    row["distance_meters"] = int(round(6371000 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))))
                except (KeyError, TypeError, ValueError):
                    row["distance_meters"] = None
            candidates.sort(key=lambda row: (row["distance_meters"] is None, row["distance_meters"] or 0))
        return candidates

    def place_details(self, place_id: str) -> dict[str, Any]:
        if not place_id:
            raise PlaceRejected("place_id is required")
        details = self._cache.get_or_set(f"place:{place_id}", self.PLACE_DETAILS_TTL, lambda: self.place_details_provider(place_id))
        if not details or details.get("success") is False or not details.get("name"):
            raise PlaceRejected("PLACE_ID_NOT_FOUND")
        return details

    def preview_insert(self, trip_id: str, day_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = self._require_version(trip_id, payload["current_plan_version"])
            if payload["request_id"] in state.applied_request_ids:
                return {"status": "SUCCESS", "plan_version": state.plan_version, "idempotent": True}
            original = self._find_day(state, day_id)
            day = original.model_copy(deep=True)
            details = self.place_details(payload["place_id"])
            place_city = details.get("city") or self._city_from_address(details.get("address", ""))
            if place_city and day.city and place_city.casefold() != day.city.casefold():
                return self._conflict("该地点不在当天城市", day_id)
            index = self._insert_index(day, payload.get("insert_after_item_id"))
            previous = day.items[index - 1] if index > 0 else None
            following = day.items[index] if index < len(day.items) else None
            duration = max(15, int(payload.get("preferred_duration_minutes", 90)))
            start_minutes = self._end_minutes(previous) if previous else 9 * 60
            before_route = self._route(previous, details, payload["place_id"]) if previous else None
            if before_route:
                start_minutes += round(before_route.duration_minutes)
            closing = self._hhmm(details.get("closing_time"))
            force_insert = bool(payload.get("force_insert"))
            conflict_reason = None
            if closing is not None and start_minutes + duration > closing and not force_insert:
                return self._conflict("加入该景点后无法在闭馆前完成游览", day_id, duration)
            if closing is not None and start_minutes + duration > closing:
                conflict_reason = "加入后可能无法在闭馆前完成游览"
            added = ItineraryItem(
                item_id=f"item_{uuid4().hex[:12]}", place_id=payload["place_id"], time=self._format_minutes(start_minutes),
                activity=self._activity_type(details), item_type=self._activity_type(details), name=details["name"],
                location=details["name"], duration_minutes=duration, planned_duration_hours=duration / 60,
                estimated_cost=float(details.get("estimated_cost") or 0), reason="用户手动添加",
                city=day.city, latitude=details.get("latitude"), longitude=details.get("longitude"),
                primary_category=details.get("primary_category"), user_locked=bool(payload.get("user_locked", False)),
                source="user_added", place_details_status="VERIFIED", conflict_reason=conflict_reason,
            )
            day.items.insert(index, added)
            changed = [{"action": "ADD", "item_id": added.item_id, "name": added.name}]
            cursor = start_minutes + duration
            after_route = self._route_to_item(details, payload["place_id"], following) if following else None
            if after_route:
                cursor += round(after_route.duration_minutes)
            for item in day.items[index + 1:]:
                old = item.time
                old_minutes = self._hhmm(old) or cursor
                if old_minutes < cursor:
                    item.time = self._format_minutes(cursor)
                    changed.append({"action": "SHIFT", "item_id": item.item_id, "from": old, "to": item.time})
                cursor = (self._hhmm(item.time) or cursor) + item.duration_minutes
            if (cursor > 24 * 60 or self._meal_or_return_conflict(day)) and not force_insert:
                return self._conflict("顺延后与晚餐或返程时间冲突", day_id, duration)
            if force_insert and (cursor > 24 * 60 or self._meal_or_return_conflict(day)):
                added.conflict_reason = "当天超时或与晚餐/返程冲突；你选择了仍然加入"
            routes = self._routes_for_day(day)
            validation = ConstraintValidator().validate(Itinerary(days=[day]), TravelConstraintSet()).model_dump()
            metrics = TripCraftMetricEvaluator().evaluate(Itinerary(days=[day]), {}, ConstraintValidator().validate(Itinerary(days=[day]), TravelConstraintSet())).model_dump()
            patch_id = f"patch_{uuid4().hex}"
            preview = {"status": "PREVIEW", "patch_id": patch_id, "updated_day_plan": day.model_dump(),
                       "updated_route_segments": [r.model_dump() for r in routes], "validation": validation,
                       "tripcraft_metrics": metrics, "changed_items": changed, "plan_version": state.plan_version}
            state.pending_patches[patch_id] = {
                "day_id": day_id, "day": day.model_dump(),
                "routes": [r.model_dump() for r in routes],
                "request_id": payload["request_id"], "changed_items": changed,
            }
            self._save(state, state.plan_version)
            return preview

    def apply_patch(self, trip_id: str, patch_id: str, version: int, request_id: str) -> dict[str, Any]:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.mutation_results:
                return copy.deepcopy(current.mutation_results[request_id])
            state = self._require_version(trip_id, version)
            patch = state.pending_patches.get(patch_id)
            if not patch:
                raise PlaceRejected("PATCH_NOT_FOUND")
            index = next(i for i, day in enumerate(state.days) if (day.day_id or f"day_{day.day_number}") == patch["day_id"])
            state.history.append({
                "plan_version": state.plan_version,
                "days": [d.model_dump() for d in state.days],
                "summary": patch.get("summary") or "已加入地点并重算当天行程",
                "changed_items": copy.deepcopy(patch.get("changed_items") or []),
            })
            state.days[index] = DayPlan(**patch["day"])
            state.route_segments_by_day[patch["day_id"]] = [RouteSegment(**row) for row in patch["routes"]]
            state.plan_version += 1
            state.applied_request_ids.append(request_id)
            state.pending_patches.clear()
            result = {"status": "SUCCESS", "updated_day_plan": state.days[index].model_dump(),
                      "updated_route_segments": patch["routes"], "changed_items": [],
                      "plan_version": state.plan_version}
            state.mutation_results[request_id] = result
            self._save(state, version)
            return result

    def preview_reorder(
        self, trip_id: str, day_id: str, ordered_item_ids: list[str], version: int, request_id: str,
    ) -> dict[str, Any]:
        """Prepare a reorder as a versioned, reversible patch without saving it."""
        with self._lock:
            state = self._require_version(trip_id, version)
            if request_id in state.applied_request_ids:
                return {"status": "SUCCESS", "plan_version": state.plan_version, "idempotent": True}
            original = self._find_day(state, day_id)
            existing_ids = [item.item_id for item in original.items]
            if len(ordered_item_ids) != len(set(ordered_item_ids)) or set(ordered_item_ids) != set(existing_ids):
                raise PlaceRejected("REORDER_ITEMS_MISMATCH")
            old_index = {item_id: index for index, item_id in enumerate(existing_ids)}
            new_index = {item_id: index for index, item_id in enumerate(ordered_item_ids)}
            moved_locked = [
                item.name or item.location for item in original.items
                if item.user_locked and old_index[item.item_id] != new_index[item.item_id]
            ]
            if moved_locked:
                raise PlaceRejected(f"请先解锁再排序：{'、'.join(moved_locked)}")
            if ordered_item_ids == existing_ids:
                return {"status": "SUCCESS", "plan_version": state.plan_version, "idempotent": True}

            day = original.model_copy(deep=True)
            by_id = {item.item_id: item for item in day.items}
            day.items = [by_id[item_id] for item_id in ordered_item_ids]
            routes = self._reschedule_day(day)
            for item in day.items:
                if old_index[item.item_id] != new_index[item.item_id]:
                    item.user_locked = True
            changed = [{"action": "REORDER", "day_id": day_id,
                        "ordered_item_ids": ordered_item_ids, "from_item_ids": existing_ids}]
            conflicts = []
            if any((self._hhmm(item.time) or 0) + item.duration_minutes > 24 * 60 for item in day.items):
                conflicts.append("调整后当天行程超过 24:00")
            if self._meal_or_return_conflict(day):
                conflicts.append("调整后晚餐或返程时间可能过晚")
            patch_id = f"patch_{uuid4().hex}"
            state.pending_patches[patch_id] = {
                "day_id": day_id, "day": day.model_dump(),
                "routes": [route.model_dump() for route in routes], "request_id": request_id,
                "changed_items": changed, "summary": "已手动调整当天地点顺序并重算路线",
            }
            self._save(state, state.plan_version)
            return {"status": "PREVIEW", "patch_id": patch_id,
                    "updated_day_plan": day.model_dump(),
                    "updated_route_segments": [route.model_dump() for route in routes],
                    "changed_items": changed, "plan_version": state.plan_version,
                    "conflicts": conflicts}

    def reorder_day(
        self, trip_id: str, day_id: str, ordered_item_ids: list[str], version: int, request_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.mutation_results:
                return copy.deepcopy(current.mutation_results[request_id])
            state = self._require_version(trip_id, version)
            day = self._find_day(state, day_id)
            existing_ids = [item.item_id for item in day.items]
            if len(ordered_item_ids) != len(set(ordered_item_ids)) or set(ordered_item_ids) != set(existing_ids):
                raise PlaceRejected("REORDER_ITEMS_MISMATCH")
            old_index = {item_id: index for index, item_id in enumerate(existing_ids)}
            new_index = {item_id: index for index, item_id in enumerate(ordered_item_ids)}
            moved_locked = [item.name or item.location for item in day.items if item.user_locked and old_index[item.item_id] != new_index[item.item_id]]
            if moved_locked:
                raise PlaceRejected(f"请先解锁再排序：{'、'.join(moved_locked)}")
            if ordered_item_ids == existing_ids:
                return {"status": "SUCCESS", "plan_version": state.plan_version, "idempotent": True}

            self._append_history(state, "已手动调整当天地点顺序", [
                {"action": "REORDER", "day_id": day_id, "ordered_item_ids": ordered_item_ids}
            ])
            by_id = {item.item_id: item for item in day.items}
            day.items = [by_id[item_id] for item_id in ordered_item_ids]
            routes = self._reschedule_day(day)
            for item in day.items:
                if old_index[item.item_id] != new_index[item.item_id]:
                    item.user_locked = True
            state.route_segments_by_day[day_id] = routes
            state.plan_version += 1
            state.applied_request_ids.append(request_id)
            result = {
                "status": "SUCCESS", "plan_version": state.plan_version,
                "updated_day_plan": day.model_dump(),
                "updated_route_segments": [route.model_dump() for route in routes],
            }
            state.mutation_results[request_id] = result
            self._save(state, version)
            return copy.deepcopy(result)

    def set_item_lock(
        self, trip_id: str, day_id: str, item_id: str, locked: bool, version: int, request_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.mutation_results:
                return copy.deepcopy(current.mutation_results[request_id])
            state = self._require_version(trip_id, version)
            day = self._find_day(state, day_id)
            item = next((row for row in day.items if row.item_id == item_id), None)
            if item is None:
                raise PlaceRejected("ITEM_NOT_FOUND")
            if item.source=="transport" and not locked:
                raise PlaceRejected("请通过站点选择按钮更换机场或火车站")
            if item.user_locked == locked:
                return {"status": "SUCCESS", "plan_version": state.plan_version, "idempotent": True}
            self._append_history(state, f"已{'锁定' if locked else '解锁'}「{item.name or item.location}」", [{
                "action": "LOCK" if locked else "UNLOCK", "item_id": item_id,
            }])
            item.user_locked = locked
            state.plan_version += 1
            state.applied_request_ids.append(request_id)
            result = {"status": "SUCCESS", "plan_version": state.plan_version, "item": item.model_dump()}
            state.mutation_results[request_id] = result
            self._save(state, version)
            return copy.deepcopy(result)

    def delete_item(self, trip_id: str, day_id: str, item_id: str, version: int, request_id: str) -> dict[str, Any]:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.mutation_results:
                return copy.deepcopy(current.mutation_results[request_id])
            state = self._require_version(trip_id, version)
            day = self._find_day(state, day_id)
            item = next((row for row in day.items if row.item_id == item_id), None)
            if item is None:
                raise PlaceRejected("ITEM_NOT_FOUND")
            if item.user_locked:
                raise PlaceRejected("该地点已锁定，请先解锁再删除")
            self._append_history(state, f"已删除「{item.name or item.location}」", [{
                "action": "DELETE", "item_id": item_id, "name": item.name or item.location,
            }])
            day.items = [row for row in day.items if row.item_id != item_id]
            routes = self._reschedule_day(day)
            state.route_segments_by_day[day_id] = routes
            state.plan_version += 1
            state.applied_request_ids.append(request_id)
            result = {
                "status": "SUCCESS", "plan_version": state.plan_version,
                "updated_day_plan": day.model_dump(),
                "updated_route_segments": [route.model_dump() for route in routes],
            }
            state.mutation_results[request_id] = result
            self._save(state, version)
            return copy.deepcopy(result)

    def rollback(self, trip_id: str, version: int) -> WorkspaceState:
        with self._lock:
            state = self._require_version(trip_id, version)
            if not state.history:
                raise PlaceRejected("NO_REVERSIBLE_CHANGE")
            previous = state.history.pop()
            if "previous_hotels" in previous:
                state.selected_hotels_by_city = {k:HotelCandidate(**h) for k,h in previous["previous_hotels"].items()}
                state.hotel_selection_status = previous["previous_status"]
            state.days = [DayPlan(**day) for day in previous.get("days") or []]
            state.route_segments_by_day.clear()
            state.pending_patches.clear()
            state.plan_version += 1
            self._save(state, version)
            return copy.deepcopy(state)

    def hotel_candidates(self, trip_id: str) -> dict[str, list[HotelCandidate]]:
        with self._lock:
            state = self.get(trip_id)
            cities = list(dict.fromkeys(day.city for day in state.days if day.city))
            for city in cities:
                if city in state.hotel_candidates_by_city:
                    continue
                rows = self._cache.get_or_set(f"hotel:{city}", self.HOTEL_SEARCH_TTL,
                    lambda city=city: self.place_search_provider(query=f"hotels in {city}", location=city, place_type="lodging", limit=10))
                candidates = []
                for row in rows:
                    loc = row.get("location") or {}
                    if not row.get("place_id") or loc.get("lat") is None:
                        continue
                    rating, count = row.get("rating"), row.get("user_rating_count")
                    rating_value = float(rating or 0)
                    if rating_value < 4.2 or not row.get("place_id"):
                        continue
                    stable_rating = rating_value if not count else rating_value * min(1.0, (int(count) / 200) ** .5)
                    candidates.append(HotelCandidate(
                        place_id=row["place_id"], name=row.get("name", ""), address=row.get("address") or "",
                        latitude=loc["lat"], longitude=loc["lng"], city=city, rating=rating,
                        user_rating_count=count, map_uri=row.get("map_uri"),
                        primary_type="lodging", business_status=row.get("business_status"), estimated_price=None,
                        price_source=None, room_rules_verified=False,
                        room_rules={rule: "unknown" for rule in ("smoking", "children_under_10", "pets", "parties", "overnight_visitors")},
                        ranking_score=stable_rating,
                    ))
                state.hotel_candidates_by_city[city] = sorted(candidates, key=lambda h: h.ranking_score, reverse=True)[:10]
            state.hotel_selection_status = "WAITING_USER_SELECTION" if cities else "NOT_STARTED"
            self._save(state, state.plan_version)
            return copy.deepcopy(state.hotel_candidates_by_city)

    def apply_place_alternatives(self, trip_id: str, city: str, version: int, choices: dict) -> WorkspaceState:
        # Fetch outside the workspace lock so other buttons/read requests remain responsive.
        if any(len(ids) > 5 for ids in choices.values()):
            raise PlaceRejected("每类最多保留5个备选")
        details = {}
        for place_id in dict.fromkeys(pid for ids in choices.values() for pid in ids):
            row = self.place_details(place_id)
            if row.get("latitude") is None or row.get("longitude") is None:
                raise PlaceRejected("备选地点缺少可核实坐标")
            if city.removesuffix("市") not in str(row.get("address") or ""):
                raise PlaceRejected("备选地点不在当前城市")
            details[place_id] = row
        def distance(row, points):
            return sum(math.hypot((point.latitude-row["latitude"])*111, (point.longitude-row["longitude"])*96)
                       for point in points if point.latitude is not None and point.longitude is not None)
        with self._lock:
            state = self._require_version(trip_id, version)
            self._append_history(state, "按沿途位置选择酒店和餐厅备选", [])
            state.place_alternatives = choices
            days = [day for day in state.days if day.city == city]
            hotels = [pid for pid in choices["hotels"] if "lodging" in (details[pid].get("types") or [])]
            if hotels:
                anchors = [item for day in days for item in day.items if item.activity == "attraction"]
                pid = min(hotels, key=lambda pid: distance(details[pid], anchors))
                row = details[pid]
                hotel = HotelCandidate(place_id=pid, city=city, name=row["name"], address=row.get("address") or "",
                    latitude=row["latitude"], longitude=row["longitude"], rating=row.get("rating"))
                state.selected_hotels_by_city[city] = hotel
                self._lock_hotel_nodes(state, city, hotel)
                for day in days:
                    for item in day.items:
                        if item.place_id == pid:
                            item.user_locked = False
                state.hotel_selection_status = "CONFIRMED"
            for day in days:
                for index, item in enumerate(day.items):
                    ids = choices.get(item.activity, [])
                    if not ids or item.user_locked:
                        continue
                    neighbours = [other for other in day.items[max(0,index-1):index+2] if other is not item]
                    eligible = [pid for pid in ids if "restaurant" in (details[pid].get("types") or [])
                                and any(p.latitude is not None for p in neighbours)
                                and distance(details[pid], neighbours) <= 5]
                    if not eligible:
                        continue
                    pid = min(eligible, key=lambda pid: distance(details[pid], neighbours))
                    row = details[pid]
                    item.place_id = pid
                    item.name = item.location = row["name"]
                    item.latitude, item.longitude = row["latitude"], row["longitude"]
                    item.source = "user_alternative"
                    item.user_locked = False
                    item.reason = "从用户备选按相邻景点位置择近安排；实际交通待核实"
                    item.place_details_status = "VERIFIED"
            state.route_segments_by_day.clear()
            state.pending_patches.clear()
            state.plan_version += 1
            self._save(state, version)
            return copy.deepcopy(state)

    def select_hotel(self, trip_id: str, city: str, place_id: str, version: int, request_id: str) -> WorkspaceState:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.applied_request_ids:
                return current
            state = self._require_version(trip_id, version)
            candidate = next((h for h in state.hotel_candidates_by_city.get(city, []) if h.place_id == place_id), None)
            if not candidate:
                details = self.place_details(place_id)
                if "lodging" not in (details.get("types") or []):
                    raise PlaceRejected("所选地点不是已核实的酒店")
                actual_city = str(details.get("city") or "").removesuffix("市")
                if actual_city and actual_city != city.removesuffix("市"):
                    raise PlaceRejected("所选酒店不在行程城市")
                if city.removesuffix("市") not in str(details.get("address") or ""):
                    raise PlaceRejected("所选酒店地址不在行程城市")
                if details.get("latitude") is None or details.get("longitude") is None:
                    raise PlaceRejected("所选酒店没有可核实位置")
                candidate = HotelCandidate(place_id=place_id, name=details["name"], address=details.get("address") or "",
                    latitude=details["latitude"], longitude=details["longitude"], city=city, rating=details.get("rating"),
                    estimated_price=None, price_source=None, room_rules_verified=False)
            if not any(d.city==city for d in state.days):
                raise PlaceRejected("该城市不在当前行程")
            self._append_history(state,f"选择酒店 · {candidate.name}",[])
            state.history[-1]["previous_hotels"] = {key:h.model_dump() for key,h in state.selected_hotels_by_city.items()}
            state.history[-1]["previous_status"] = state.hotel_selection_status
            state.pending_patches.clear()
            state.selected_hotels_by_city[city] = candidate
            self._lock_hotel_nodes(state, city, candidate)
            state.route_segments_by_day.clear()
            for day in state.days:
                if day.city == city:
                    state.route_segments_by_day[day.day_id or f"day_{day.day_number}"] = self._reschedule_day(day)
            cities = {day.city for day in state.days if day.city}
            state.hotel_selection_status = "CONFIRMED" if cities <= set(state.selected_hotels_by_city) else "WAITING_USER_SELECTION"
            state.plan_version += 1; state.applied_request_ids.append(request_id)
            self._save(state, version)
            return copy.deepcopy(state)

    def meal_options(self, day, item_id, keyword):
        index = next((j for j,i in enumerate(day.items) if i.item_id==item_id and i.activity in ("lunch","dinner")),None)
        if index is None:
            raise PlaceRejected("该餐位已变化，请刷新行程")
        anchors = []
        for side in (day.items[:index][::-1],day.items[index+1:]):
            anchors.append(next((i for i in side if not self._pending_meal(i) and i.latitude is not None and i.longitude is not None), None))
        def distance(a,b):
            return math.hypot((a[0]-b[0])*111, (a[1]-b[1])*111*math.cos(math.radians(a[0])))
        points = [(a.latitude,a.longitude) if a else None for a in anchors]
        rows = {}
        keyword = keyword.strip()
        if not keyword:
            for point in points:
                if not point:
                    continue
                center = f"{point[1]:.6f},{point[0]:.6f}"
                matches = self.place_search_provider(query="",location=day.city,place_type="restaurant",limit=20,center=center)
                for r in matches:
                    if r.get("place_id"):
                        rows[r["place_id"]] = r
        if keyword or not rows:
            rows = {r["place_id"]:r for r in self.discover_stays_and_dining(day.city,"restaurant","mid",keyword,report_failure=True)}
        result = []
        for row in rows.values():
            label = " ".join(str(row.get(k) or "") for k in ("name","amap_category","cuisine"))
            if not keyword and re.search(r"咖啡|coffee|caf[eé]|伴手礼|特产|茶饮|饮品|奶茶|酒吧|甜品|蛋糕|面包|冰淇淋|冷饮|糕点|便利店|烟酒|茶馆|水果店|烘焙|小卖部",label,re.I):
                continue
            loc = row.get("location") or {}
            if loc.get("lat") is None or loc.get("lng") is None:
                continue
            point = (loc["lat"],loc["lng"])
            distances = [distance(p,point) if p else None for p in points]
            leg = [d for d in distances if d is not None]
            detour = max(0,sum(leg)-(distance(*points) if all(points) else 0))
            count = max(0,int(row.get("user_rating_count") or 0))
            rating = float(row.get("rating") or 0)
            confidence = count/(count+30) if count else 0.25
            quality = (rating-4)*confidence if rating else -0.4
            if not keyword and re.search("中餐厅|正餐|贵州菜|火锅|川菜|家常菜|炒菜|本地菜|黔菜",label):
                quality += 0.15
            score = detour + 0.25*min(leg,default=0) - 1.2*quality
            if keyword and keyword in row["name"]:
                score -= 4
            result.append({**row,"before_km":round(distances[0],1) if points[0] else None,
                           "after_km":round(distances[1],1) if points[1] else None,
                           "detour_km":round(detour,1) if all(points) else None,"score":score})
        return {"results":sorted(result,key=lambda r:r["score"]),
                "anchors":[(i.name or i.location) if i else "" for i in anchors]}

    def select_restaurant(self, trip_id: str, city: str, place_id: str, meal: str, version: int, request_id: str, day_id=None, item_id=None) -> WorkspaceState:
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.applied_request_ids:
                return current
            state = self._require_version(trip_id, version)
            details = self.place_details(place_id)
            if "restaurant" not in (details.get("types") or []) or details.get("latitude") is None or details.get("longitude") is None:
                raise PlaceRejected("所选地点不是有准确位置的餐厅")
            actual_city = str(details.get("city") or "").removesuffix("市")
            if actual_city and actual_city != city.removesuffix("市"):
                raise PlaceRejected("所选餐厅不在行程城市")
            if city.removesuffix("市") not in str(details.get("address") or ""):
                raise PlaceRejected("所选餐厅地址不在行程城市")
            if bool(day_id) != bool(item_id):
                raise PlaceRejected("请指定具体日期和餐位")
            choices = []
            for day in state.days:
                if (day_id and day.day_id != day_id) or day.city != city:
                    continue
                for index, item in enumerate(day.items):
                    if (item_id and item.item_id != item_id) or item.activity != meal or (item.user_locked and item.source != "user_added"):
                        continue
                    neighbours = []
                    for side in (day.items[:index][::-1], day.items[index+1:]):
                        anchor = next((i for i in side if not self._pending_meal(i) and i.latitude is not None and i.longitude is not None), None)
                        if anchor:
                            neighbours.append(anchor)
                    distances = [math.hypot((other.latitude-details["latitude"])*111_000,
                                             (other.longitude-details["longitude"])*96_000)
                                 for other in neighbours if other.latitude is not None and other.longitude is not None]
                    if distances or day_id:
                        choices.append((max(distances, default=0), day, item))
            if not choices:
                raise PlaceRejected("没有可安排的餐位或邻近地点尚未定位")
            distance, day, item = min(choices, key=lambda row: (row[2].source != "user_added", row[0]))
            if not day_id and distance > 5000:
                raise PlaceRejected("餐厅离当天相邻地点超过5公里，请选择沿途餐厅")
            state.history.append({"plan_version": state.plan_version, "days": [d.model_dump() for d in state.days],
                                  "summary": f"用户选择{details['name']}", "changed_items": [{"action": "REPLACE", "item_id": item.item_id, "name": details["name"]}]})
            item.name = item.location = details["name"]
            item.city = day.city
            item.place_id = place_id
            item.latitude, item.longitude = details["latitude"], details["longitude"]
            item.rating = details.get("rating")
            item.item_type = "restaurant"
            item.place_details_status = "VERIFIED"
            item.user_locked = True
            item.source = "user_added"
            item.reason = "用户确认的餐厅，价格和营业时间以到店为准"
            state.route_segments_by_day[day.day_id or f"day_{day.day_number}"] = self._reschedule_day(day)
            if day.departure_cutoff and any((self._hhmm(i.time) or 0)+i.duration_minutes > self._hhmm(day.departure_cutoff) for i in day.items if i.activity!="departure"):
                raise PlaceRejected("用餐后会占用返程预留时间，请选择更近的餐厅")
            state.pending_patches.clear()
            state.plan_version += 1
            state.applied_request_ids.append(request_id)
            self._save(state, version)
            return copy.deepcopy(state)

    def use_recommended(self, trip_id: str, cities: list[str], version: int, request_id: str) -> WorkspaceState:
        state = self.get(trip_id)
        targets = cities or list(state.hotel_candidates_by_city)
        current_version = version
        for city in targets:
            candidates = state.hotel_candidates_by_city.get(city) or []
            if not candidates:
                raise PlaceRejected(f"NO_HOTEL_CANDIDATE:{city}")
            state = self.select_hotel(trip_id, city, candidates[0].place_id, current_version, f"{request_id}:{city}")
            current_version = state.plan_version
        return state

    def routes(self, trip_id: str, day_id: str) -> list[RouteSegment]:
        state = self.get(trip_id)
        day = self._find_day(state, day_id)
        existing = state.route_segments_by_day.get(day_id)
        pairs = self.route_pairs(day)
        invalid = existing is not None and (not self.routes_match(day, existing) or any(
            route.status == "REAL_ROUTE" and (self._unresolved_location(left) or self._unresolved_location(right)
                or not self._route_geometry_valid(route.polyline, left, right))
            for route, (left, right) in zip(existing, pairs)))
        if existing is not None and not invalid:
            return existing
        routes = self._routes_for_day(day)
        with self._lock:
            current = self.get(trip_id)
            if current.plan_version == state.plan_version:
                current.route_segments_by_day[day_id] = routes
                self._save(current, current.plan_version)
        return routes

    def refresh_routes(self, trip_id: str) -> None:
        try:
            for day in self.get(trip_id).days:
                self.routes(trip_id, day.day_id or f"day_{day.day_number}")
        finally:
            self._refreshing.discard(trip_id)

    @staticmethod
    def _pending_meal(item):
        return item.activity in ("lunch", "dinner") and (not item.place_id or
            bool(re.search("待定|待选|当地特色餐厅",item.name or item.location)))

    @classmethod
    def route_pairs(cls, day):
        points = [i for i in day.items if not cls._pending_meal(i)]
        return list(zip(points,points[1:]))

    @classmethod
    def routes_match(cls, day, rows):
        return [(r.from_item_id,r.to_item_id) for r in rows] == [
            (a.item_id,b.item_id) for a,b in cls.route_pairs(day)]

    def select_terminal(self,trip_id,req,leg,place_id,version,request_id):
        mode = req.get(leg+"_mode")
        t = req.get(leg+"_time")
        if leg not in ("arrival","departure") or mode not in ("飞机","火车") or not t:
            raise PlaceRejected("请先确认票面交通方式和时间")
        details = self.place_details(place_id)
        kind = "airport" if mode=="飞机" else "railway"
        if kind not in (details.get("types") or []) or any(details.get(k) is None for k in ("latitude","longitude")):
            raise PlaceRejected("请重新选择匹配的机场或火车站")
        with self._lock:
            current = self.get(trip_id)
            if request_id in current.applied_request_ids:
                return current
            state = self._require_version(trip_id,version)
            arrival = leg=="arrival"
            day = state.days[0 if arrival else -1]
            self._append_history(state,"选择站点 · "+details["name"],[])
            day.items = [i for i in day.items if i.activity!=leg]
            if arrival and day.items and day.items[0].source=="hotel_selection":
                day.items.pop(0)
            if not arrival:
                day.items = [i for i in day.items if i.activity!="return_to_hotel"]
                if len(day.items)>1 and day.items[-1].source=="hotel_selection":
                    day.items.pop()
                day.accommodation = None
                day.departure_cutoff = self._format_minutes(max(0,self._hhmm(t)-(180 if mode=="飞机" else 90)))
            minutes = (60 if mode=="飞机" else 30) if arrival else (120 if mode=="飞机" else 45)
            clock = self._hhmm(t) if arrival else self._hhmm(t)-minutes
            if clock<0:
                raise PlaceRejected("请将前一晚纳入行程，预留跨日到站时间")
            address = details.get("address") or details["name"]
            reason = (f"{mode}到达 · 预留{minutes}分钟出站" if arrival else
                      f"{mode} · {t}{'起飞' if mode=='飞机' else '发车'} · 提前{minutes}分钟到达")
            day.items.insert(0 if arrival else len(day.items), ItineraryItem(activity=leg,source="transport",
                user_locked=True,place_id=place_id,latitude=details["latitude"],longitude=details["longitude"],
                city=day.city,time=self._format_minutes(clock),duration_minutes=minutes,name=details["name"],
                location=address,place_details_status="VERIFIED",reason=reason+" · "+address))
            state.route_segments_by_day[day.day_id]=self._reschedule_day(day)
            state.pending_patches.clear()
            state.plan_version+=1
            state.applied_request_ids.append(request_id)
            self._save(state,version)
            return state

    def ensure_arrival(self, trip_id, requirement):
        with self._lock:
            state = self.get(trip_id)
            day = state.days[0]
            if not ((day.city or "").removesuffix("市") == "贵阳" or any(
                    (i.region or "").startswith("贵阳") for i in day.items)) or any(
                    i.activity=="arrival" or "机场" in (i.name or i.location) for i in day.items):
                return state
            t = requirement.get("arrival_time")
            if not t or requirement.get("arrival_mode") != "飞机":
                return state
            if day.items and day.items[0].source == "hotel_selection":
                day.items.pop(0)
            day.items.insert(0, ItineraryItem(activity="arrival", time=t, duration_minutes=60, city=day.city,
                name="贵阳龙洞堡国际机场", location="贵阳市南明区机场路1号", place_id="B035302E3I",
                latitude=26.537812, longitude=106.805223, place_details_status="VERIFIED",
                reason="按贵阳龙洞堡国际机场到达 · 南明区机场路1号 · 预留60分钟取行李及出站"))
            state.route_segments_by_day.pop(day.day_id,None)
            state.pending_patches.clear()
            self._save(state,state.plan_version)
            return state

    def _routes_for_day(self, day: DayPlan) -> list[RouteSegment]:
        return [self._route_items(left, right) for left, right in self.route_pairs(day)]

    def _route_items(self, left: ItineraryItem, right: ItineraryItem) -> RouteSegment:
        mode = ("DRIVE" if right.activity=="departure" or (left.activity=="arrival" and left.source=="transport")
                else "TRANSIT" if left.activity=="arrival" else self._mode(right.transport))
        if self._unresolved_location(left) or self._unresolved_location(right):
            return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                travel_mode=mode, duration_minutes=0, status="FALLBACK", warning="住宿或餐食地点待确认，无法核实该段路线")
        if all(item.latitude is not None and item.longitude is not None for item in (left, right)):
            gap = math.hypot((left.latitude-right.latitude)*111_000, (left.longitude-right.longitude)*96_000)
            if gap < 30 and (left.location == right.location or (left.activity == "hotel" and right.activity == "breakfast")):
                return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                    travel_mode="WALK", duration_minutes=0, status="FALLBACK", warning="同一地点，无需交通；如为早餐请确认酒店周边餐厅")
        origin = f"{left.longitude},{left.latitude}" if left.latitude is not None and left.longitude is not None else left.location
        destination = f"{right.longitude},{right.latitude}" if right.latitude is not None and right.longitude is not None else right.location
        city = (left.city or right.city) if not left.city or not right.city or left.city.removesuffix("市")==right.city.removesuffix("市") else None
        key = f"route:v2:{origin}:{destination}:{mode}:{city}"
        kwargs = {"origin": origin, "destination": destination, "mode": mode}
        if mode == "TRANSIT" and city:
            kwargs["city"] = city
        data = self._cache.get_or_set(key, self.ROUTE_TTL, lambda: self.route_provider(**kwargs))
        if not data or data.get("success") is False:
            if all(item.latitude is not None and item.longitude is not None for item in (left, right)):
                gap = math.hypot((left.latitude-right.latitude)*111_000, (left.longitude-right.longitude)*96_000)
                alternatives = ["WALK", "DRIVE"] if gap <= 2500 else ["DRIVE", "WALK"]
                for alternative in alternatives:
                    if alternative == mode or (alternative == "WALK" and gap > 3500):
                        continue
                    other = self._cache.get_or_set(f"route:v2:{origin}:{destination}:{alternative}:{city}", self.ROUTE_TTL,
                        lambda alternative=alternative: self.route_provider(origin=origin, destination=destination, mode=alternative))
                    if other and other.get("success") and self._route_geometry_valid(other.get("polyline") or [], left, right):
                        return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                            travel_mode=alternative, duration_minutes=float(other.get("duration_minutes") or 0),
                            distance_meters=round(float(other["distance_km"])*1000) if other.get("distance_km") is not None else None,
                            polyline=other["polyline"], encoded_polyline=other.get("encoded_polyline"), status="REAL_ROUTE",
                            warning=f"原定{mode}未查到路线；可改用{'步行' if alternative == 'WALK' else '驾车'}，耗时已核实")
            fallback_minutes = 60.0
            return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                travel_mode=mode, duration_minutes=fallback_minutes, status="FALLBACK",
                warning="路线数据暂不可用；路线/耗时待核实，地图不绘制假路线")
        points = data.get("polyline") or []
        if len(points) < 2:
            return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                travel_mode=mode, duration_minutes=float(data.get("duration_minutes") or 0), status="FALLBACK",
                warning="路线规划未返回可绘制的真实路线；地图不绘制直线代替")
        if not self._route_geometry_valid(points, left, right):
            return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
                travel_mode=mode, duration_minutes=0, status="FALLBACK",
                warning="路线端点与行程地点不一致；地图不绘制错误路线")
        alternative_mode = None
        alternative_minutes = None
        duration = float(data.get("duration_minutes") or 0)
        if mode == "TRANSIT" and duration >= 45 and city:
            drive = self._cache.get_or_set(f"route:v2:{origin}:{destination}:DRIVE:{city}", self.ROUTE_TTL,
                lambda: self.route_provider(origin=origin, destination=destination, mode="DRIVE"))
            if drive and drive.get("success") and self._route_geometry_valid(drive.get("polyline") or [], left, right):
                drive_minutes = float(drive.get("duration_minutes") or 0)
                if 0 < drive_minutes <= duration - 20:
                    alternative_mode, alternative_minutes = "DRIVE", drive_minutes
        return RouteSegment(segment_id=f"seg_{uuid4().hex[:10]}", from_item_id=left.item_id, to_item_id=right.item_id,
            travel_mode=mode, duration_minutes=float(data.get("duration_minutes") or 0),
            distance_meters=round(float(data["distance_km"])*1000) if data.get("distance_km") is not None else None,
            encoded_polyline=data.get("encoded_polyline"), polyline=points, status="REAL_ROUTE",
            alternative_mode=alternative_mode, alternative_duration_minutes=alternative_minutes,
            warning=f"打车约 {alternative_minutes:.0f} 分钟，比公交快 {duration-alternative_minutes:.0f} 分钟" if alternative_mode else None)

    @staticmethod
    def _unresolved_location(item: ItineraryItem) -> bool:
        return any(bool(re.search(r"待定|酒店/附近早餐店|^酒店$|^住宿点", value or ""))
                   for value in (item.name, item.location))

    @staticmethod
    def _route_geometry_valid(points: list, left: ItineraryItem, right: ItineraryItem) -> bool:
        if len(points) < 2:
            return False
        if any(item.latitude is None or item.longitude is None for item in (left, right)):
            return True
        def distance(a_lat, a_lng, b_lat, b_lng):
            return math.hypot((a_lat - b_lat) * 111_000, (a_lng - b_lng) * 96_000)
        first, last = points[0], points[-1]
        lat1, lng1 = (first.get("lat"), first.get("lng")) if isinstance(first, dict) else (first.lat, first.lng)
        lat2, lng2 = (last.get("lat"), last.get("lng")) if isinstance(last, dict) else (last.lat, last.lng)
        return (distance(lat1, lng1, left.latitude, left.longitude) < 2000
                and distance(lat2, lng2, right.latitude, right.longitude) < 2000
                and all(distance((p.get("lat") if isinstance(p, dict) else p.lat),
                                 (p.get("lng") if isinstance(p, dict) else p.lng), left.latitude, left.longitude) < 100_000
                        for p in points))

    def _route(self, previous: Optional[ItineraryItem], details: dict, place_id: str) -> Optional[RouteSegment]:
        if previous is None: return None
        target = ItineraryItem(time="00:00", activity="attraction", location=details["name"], duration_minutes=1,
            reason="route target", place_id=place_id)
        return self._route_items(previous, target)

    def _route_to_item(self, details: dict, place_id: str, following: Optional[ItineraryItem]) -> Optional[RouteSegment]:
        if following is None: return None
        source = ItineraryItem(time="00:00", activity="attraction", location=details["name"], duration_minutes=1,
            reason="route source", place_id=place_id)
        return self._route_items(source, following)

    def _append_history(self, state: WorkspaceState, summary: str, changed_items: list[dict[str, Any]]) -> None:
        state.history.append({
            "plan_version": state.plan_version,
            "days": [day.model_dump() for day in state.days],
            "summary": summary,
            "changed_items": copy.deepcopy(changed_items),
        })

    def _reschedule_day(self, day: DayPlan) -> list[RouteSegment]:
        """Recalculate route durations and downstream start times after a manual edit."""
        routes = self._routes_for_day(day)
        if not day.items:
            return routes
        cursor = self._hhmm(day.items[0].time)
        if cursor is None:
            cursor = 9 * 60
        day.items[0].time = self._format_minutes(cursor)
        mode_labels = {"WALK": "步行", "TRANSIT": "公共交通", "DRIVE": "驾车", "BICYCLE": "骑行", "FERRY": "轮渡", "FLIGHT": "飞机"}
        arrivals = {r.to_item_id:r for r in routes}
        for index, item in enumerate(day.items[1:], start=1):
            previous = day.items[index - 1]
            route = arrivals.get(item.item_id)
            if route is None:
                cursor = max((self._hhmm(previous.time) or cursor) + previous.duration_minutes, self._hhmm(item.time) or 0)
                item.time = self._format_minutes(cursor)
                item.transport_duration_minutes = 0
                item.transport = None
                continue
            cursor = (self._hhmm(previous.time) or cursor) + previous.duration_minutes + round(route.duration_minutes)
            if item.activity=="departure":
                if route.status=="REAL_ROUTE" and cursor > self._hhmm(item.time):
                    raise PlaceRejected("到站时间冲突，请缩短前面的安排或选择更近的地点")
                item.transport_duration_minutes = round(route.duration_minutes)
                continue
            if item.activity in ("lunch","dinner","attraction"):
                cursor = max(cursor, self._hhmm(item.time) or 0)
            item.time = self._format_minutes(cursor)
            item.transport_duration_minutes = round(route.duration_minutes)
            item.transport = (f"{mode_labels.get(route.travel_mode, route.travel_mode)} 约{round(route.duration_minutes)}分钟"
                              if route.status == "REAL_ROUTE" else f"{mode_labels.get(route.travel_mode, route.travel_mode)}路线待核实")
        return routes

    @staticmethod
    def _lock_hotel_nodes(state: WorkspaceState, city: str, hotel: HotelCandidate) -> None:
        for day in state.days:
            if day.city != city: continue
            hotel_item = lambda time_value: ItineraryItem(time=time_value, activity="hotel", item_type="hotel", name=hotel.name,
                location=hotel.name, duration_minutes=1, estimated_cost=0, reason="用户确认酒店", city=city,
                place_id=hotel.place_id, latitude=hotel.latitude, longitude=hotel.longitude, user_locked=True,
                source="hotel_selection", place_details_status="VERIFIED")
            day.items = [item for item in day.items if item.source != "hotel_selection" and not
                         (item.activity == "return_to_hotel" and WorkspaceService._unresolved_location(item))]
            for item in day.items:
                if item.activity == "breakfast" and (WorkspaceService._unresolved_location(item) or item.place_details_status=="ANCHOR_ONLY"):
                    item.location = hotel.name
                    item.name = "酒店周边早餐（餐厅待选）"
                    item.place_id = hotel.place_id
                    item.latitude, item.longitude = hotel.latitude, hotel.longitude
                    item.place_details_status = "ANCHOR_ONLY"
                    item.reason = "以已选酒店为早餐出发点；具体早餐店须在酒店附近确认"
            start = max(0, (WorkspaceService._hhmm(day.items[0].time) or 8 * 60) - 5) if day.items else 8 * 60
            end = max(22 * 60, (WorkspaceService._hhmm(day.items[-1].time) or 21 * 60) + day.items[-1].duration_minutes + 30) if day.items else 22 * 60
            if day.departure_cutoff:
                day.items = [i for i in day.items if i.activity != "return_to_hotel"]
                if day.items and day.items[0].activity != "arrival" and start + 1 <= WorkspaceService._hhmm(day.departure_cutoff):
                    day.items.insert(0, hotel_item(WorkspaceService._format_minutes(start)))
                day.accommodation = None
                continue
            if not day.items or day.items[0].activity != "arrival":
                day.items.insert(0, hotel_item(WorkspaceService._format_minutes(start)))
            day.items.append(hotel_item(WorkspaceService._format_minutes(min(end, 23 * 60 + 59))))
            day.accommodation = hotel.name

    def _require_version(self, trip_id: str, version: int) -> WorkspaceState:
        state = self.get(trip_id)
        if state.plan_version != version: raise PlanVersionConflict(f"expected {state.plan_version}, got {version}")
        return state

    @staticmethod
    def _find_day(state: WorkspaceState, day_id: str) -> DayPlan:
        for day in state.days:
            if (day.day_id or f"day_{day.day_number}") == day_id: return day
        raise WorkspaceNotFound(day_id)

    @staticmethod
    def _insert_index(day: DayPlan, after: Optional[str]) -> int:
        if not after: return 0
        for index, item in enumerate(day.items):
            if item.item_id == after: return index + 1
        raise PlaceRejected("INSERT_ANCHOR_NOT_FOUND")

    @staticmethod
    def _hhmm(value: Optional[str]) -> Optional[int]:
        if not value: return None
        match = re.match(r"^(\d{1,2}):(\d{2})$", value)
        return int(match.group(1))*60+int(match.group(2)) if match else None

    def _end_minutes(self, item: Optional[ItineraryItem]) -> int:
        return (self._hhmm(item.time) or 0) + (item.duration_minutes if item else 0)

    @staticmethod
    def _format_minutes(value: int) -> str:
        return f"{value//60:02d}:{value%60:02d}"

    @staticmethod
    def _city_from_address(address: str) -> Optional[str]:
        return None  # Text Search is city-biased; explicit provider city wins when available.

    @staticmethod
    def _activity_type(details: dict) -> str:
        types = details.get("types") or []
        return "restaurant" if "restaurant" in types else "attraction"

    @staticmethod
    def _mode(transport: Optional[str]) -> str:
        text = (transport or "").lower()
        if any(k in text for k in ("walk", "步行")): return "WALK"
        if any(k in text for k in ("drive", "taxi", "自驾", "出租", "驾车", "打车")): return "DRIVE"
        if any(k in text for k in ("bicycle", "bike", "自行车")): return "BICYCLE"
        if any(k in text for k in ("ferry", "船")): return "FERRY"
        if any(k in text for k in ("flight", "航班")): return "FLIGHT"
        return "TRANSIT"

    def _meal_or_return_conflict(self, day: DayPlan) -> bool:
        dinner = [self._hhmm(item.time) for item in day.items if item.activity == "dinner"]
        returns = [self._hhmm(item.time) for item in day.items if item.activity in ("return_to_hotel", "hotel")]
        return any(value is not None and value > 22*60 for value in dinner) or any(value is not None and value > 23*60 for value in returns)

    @staticmethod
    def _conflict(reason: str, day_id: str, duration: int = 45) -> dict[str, Any]:
        return {"status": "INSERTION_CONFLICT", "reason": reason, "alternatives": [
            {"action": "INSERT_ON_ANOTHER_DAY", "day_id": day_id}, {"action": "SHORTEN_DURATION", "duration_minutes": min(45, duration)}]}


workspace_service = WorkspaceService()
