"""Compile multi-day edits against the live workspace and commit once."""
import re
from pydantic import BaseModel
from travel_agent.place_policy import permitted, city_scope, LANDMARKS


class Task(BaseModel):
    day: int
    area: str
    places: list[str] = []


class Program(BaseModel):
    tasks: list[Task]
    exclude: list[str] = []
    clarify: str = ""


def normalized(text):
    text = re.sub(r"\s+", "", text).replace("朗德", "郎德")
    text = re.sub(r"第([一二三四五六七八九十])天", lambda m: f"第{'零一二三四五六七八九十'.index(m[1])}天", text)
    return re.sub(r"[Dd](\d+)", r"第\1天", text)


def multi(text):
    s = normalized(text)
    return len(set(re.findall(r"第(\d+)天", s))) >= 2 and not re.search(
        r"怎么样|多久|多少|是否|查询|看看|[吗?？]$|天气|为什么", s
    )


def compile_tasks(text, trip, llm):
    days = {d.day_number: d for d in trip.days}
    refs = [int(n) for n in re.findall(r"第(\d+)天", text)]
    if not set(refs) <= days.keys():
        return Program(tasks=[], clarify="日期超出行程范围，请核对天数。")
    context = [
        (n, d.city, [i.name for i in d.items if i.activity == "attraction"])
        for n, d in days.items()
    ]
    if (
        re.search(r"对调|互换|交换", text)
        and len(refs) == 2
        and refs[0] != refs[1]
        and re.fullmatch(
            r"(?:请|帮我|把|将|的|行程|安排|和|与|跟|一下|顺序|对调|互换|交换|第\d+天|[，、。])+?", text
        )
    ):
        return Program(
            tasks=[
                Task(
                    day=a,
                    area=days[b].city or "",
                    places=[
                        i.name
                        for i in days[b].items
                        if i.activity == "attraction" and i.name
                    ],
                )
                for a, b in (refs, refs[::-1])
            ]
        )
    if re.search("对调|互换|交换", text):
        return Program(tasks=[], clarify="请明确要互换的两个完整日期，例如「第2天和第3天对调」。")
    if llm:
        try:
            result = llm.with_structured_output(
                Program, method="function_calling"
            ).invoke(
                [
                    (
                        "system",
                        "只解析明确的整日重排指令。每个提及日期一项，area 用原行程城市或用户指定区域，places 只列用户指定必去景点，exclude 列禁去。查询、不动某天、交换、仅改时段、餐宿或无法表达的条件必须返回 clarify，不能猜测。",
                    ),
                    ("human", f"当前行程 {context}。要求 {text}"),
                ]
            )
            if isinstance(result, Program):
                return result
        except Exception:
            pass
    tasks = []
    for n, clause in re.findall(r"第(\d+)天(.*?)(?=第\d+天|$)", text):
        match = re.fullmatch(
            r"(?:改去|改成|换成|安排在|去|回|改回)([\u4e00-\u9fff]{2,8})[，,。；;]*", clause
        )
        if match and city_scope(match[1]):
            tasks.append(Task(day=int(n), area=match[1]))
    return Program(tasks=tasks)


def execute(state, service, research, planner, req):
    def reply(msg):
        return dict(
            stage="post_plan_feedback",
            current_node="region_edit",
            need_user_input=True,
            intent_result=None,
            aggregated_result=None,
            latest_diff={},
            pending_response=msg,
            conversation_history=[dict(role="assistant", content=msg)],
        )

    def stop(reason):
        return reply(reason + " 原行程未改。")

    text = normalized(state["user_message"])
    trip = service.get(state["session_id"])
    program = compile_tasks(text, trip, getattr(research, "_llm", None))
    refs = {int(n) for n in re.findall(r"第(\d+)天", text)}
    tasks = {t.day: t for t in program.tasks}
    if program.clarify:
        return stop(program.clarify)
    swapping = (
        bool(re.search("对调|互换|交换", text))
        and bool(program.tasks)
        and all(t.places for t in program.tasks)
    )
    if (
        set(tasks) != refs
        or len(tasks) != len(program.tasks)
        or re.search("不动|不变|上午|下午|晚上|午餐|晚餐|酒店", text)
    ):
        return stop("请逐日说明要调整的整天目的地，例如「第3天去凯里，第4天回贵阳」。")
    if any(not x or x not in text for x in program.exclude):
        return stop("请确认要排除的地点。")
    req.duration_days = len(trip.days)
    req.excluded_places = list(dict.fromkeys(req.excluded_places + program.exclude))
    req.requested_places = [
        x for x in req.requested_places if not any(y in x for y in program.exclude)
    ]
    previous_names = [
        i.name or i.location
        for d in trip.days
        for i in d.items
        if i.activity == "attraction"
    ]
    original_must = set(req.requested_places)
    used = {
        i.name
        for d in trip.days
        if d.day_number not in tasks
        for i in d.items
        if i.activity == "attraction"
    }
    pool = (state.get("research_result") or {}).get("experiences", [])
    if swapping:
        pool = [
            dict(
                name=i.name,
                place_id=i.place_id,
                region=d.city,
                type="landmark",
                address=i.location,
                latitude=i.latitude,
                longitude=i.longitude,
                duration_minutes=i.duration_minutes,
                cost=i.estimated_cost,
            )
            for d in trip.days
            if d.day_number in refs
            for i in d.items
            if i.activity == "attraction"
        ]
    changes = []

    for idx, old in enumerate(trip.days):
        n = old.day_number
        if n not in tasks:
            continue
        t = tasks[n]
        area = t.area.removesuffix("市区").removesuffix("市")
        city = city_scope(area) or t.area
        if not area or (
            not swapping
            and (area not in text or any(not x or x not in text for x in t.places))
        ):
            return stop(f"请确认第{n}天的区域和景点。")
        if any(
            i.user_locked
            and i.activity not in ("arrival", "departure", "hotel", "breakfast")
            for i in old.items
        ):
            return stop(f"第{n}天有锁定安排，请先确认是否解除。")
        options = {}

        def accept(p):
            if (
                p.get("name") not in used
                and p.get("place_id")
                and p.get("type") not in ("food", "hotel")
                and (
                    area in (p.get("address") or "")
                    or (
                        swapping
                        and p.get("region") == city
                        and p.get("name") in t.places
                    )
                )
                and p.get("latitude") is not None
                and p.get("longitude") is not None
                and permitted(req, p)
                and not any(x in p["name"] for x in program.exclude)
            ):
                options[p["name"]] = p

        for p in pool:
            accept(p)
        for name in t.places + ([] if swapping else LANDMARKS.get(city, [])):
            if (
                name in options
                or name in used
                or (name not in t.places and len(options) >= 3)
            ):
                continue
            for row in research._experience_worker(
                req, "landmark", name, None, limit=4, region=area, verified_name=True
            ):
                if row.name == name:
                    accept(row.model_dump())
        if not options or any(x not in options for x in t.places):
            return stop(f"第{n}天未找到可核实且不重复的{area}景点，请补充景点全名。")
        required = [options[x] for x in t.places]
        free = [] if swapping else [p for k, p in options.items() if k not in t.places]
        day = planner._build_day(n, area, req, free, [], [], [], "TRANSIT", required)
        day.date, day.day_id, day.city = old.date, old.day_id, city
        if city in trip.selected_hotels_by_city:
            service._lock_hotel_nodes(
                trip.model_copy(update={"days": [day]}),
                city,
                trip.selected_hotels_by_city[city],
            )
        names = [i.name for i in day.items if i.activity == "attraction"]
        if (
            not names
            or not set(t.places) <= set(names)
            or any(i.conflict_reason and i.activity == "departure" for i in day.items)
        ):
            return stop(f"第{n}天安排存在冲突，请减少必去点或调整日期。")
        if any(
            not any(
                j.activity == i.activity
                and j.place_id == i.place_id
                and j.time == i.time
                for j in day.items
            )
            for i in old.items
            if i.activity in ("arrival", "departure") or i.user_locked
        ):
            return stop(f"第{n}天无法保留原班次或锁定安排。")
        used.update(names)

        if (
            names == [i.name for i in old.items if i.activity == "attraction"]
            and city == old.city
        ):
            continue
        trip.days[idx] = day
        changes.append(dict(action="UPDATE", day=n, city=city, name=" → ".join(names)))
    if any(
        any(x in (i.name or i.location) for x in program.exclude)
        for d in trip.days
        for i in d.items
        if i.activity == "attraction"
    ):
        return stop("未修改日期仍有排除地点，请确认是否扩大范围。")
    missing = [
        x
        for x in original_must
        if any(x in name for name in previous_names)
        and not any(x in name for name in used if name)
    ]
    if missing:
        return stop("本次调整会丢失必去点：" + "、".join(missing))
    if not changes:
        return stop("未找到与当前安排不同的方案。")
    saved = service.apply_chat_plan(
        state["session_id"],
        [d.model_dump() for d in trip.days],
        expected_version=trip.plan_version,
    )
    data = {"days": [d.model_dump() for d in saved.days]}
    result = reply(
        (
            "部分交通尚待核实。\n"
            if any(
                i.conflict_reason
                for d in saved.days
                if d.day_number in tasks
                for i in d.items
            )
            else ""
        )
        + "已保存以下调整：\n"
        + "\n".join(f"第{x['day']}天 · {x['city']}：{x['name']}" for x in changes)
    )
    result.update(
        itinerary=data,
        final_plan={**(state.get("final_plan") or {}), "itinerary": data},
        travel_requirement=req.model_dump(),
        latest_diff={"changed_items": changes, "plan_version": saved.plan_version},
    )
    return result
