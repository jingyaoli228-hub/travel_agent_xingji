"""REST API for the visual planning workspace and versioned local patches."""

from __future__ import annotations

from datetime import date
import copy
import re
from typing import Any, Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, BackgroundTasks
from pydantic import BaseModel

from travel_agent.graph.workflow import get_compiled_graph
from travel_agent.schemas.workspace import (
    ApplyPatchRequest, DeleteItemRequest, HotelSelectionRequest, InsertPoiRequest, VersionedMutation,
    ItemLockRequest, ReorderDayRequest, RestaurantSelectionRequest, UseRecommendedHotelsRequest,
)
from travel_agent.workspace.service import PlanVersionConflict, PlaceRejected, WorkspaceNotFound, workspace_service

router = APIRouter(prefix="/api")


class RollbackRequest(BaseModel):
    plan_version: int
    request_id: str


class CopyTripRequest(BaseModel):
    user_id: str
    start_date: Optional[str] = None


class XhsParseRequest(BaseModel):
    user_id: str
    content: str


class XhsStoreRequest(BaseModel):
    user_id: str
    import_id: str
    content: str
    places: list[dict[str, Any]]


@router.get("/places/{place_id}/guide")
def place_guide(place_id: str) -> dict[str, Any]:
    """Return sourced POI fields/photos; unavailable guide facts stay unknown."""
    if not place_id or len(place_id) > 256:
        raise HTTPException(422, detail="INVALID_PLACE_ID")
    details = workspace_service._cache.get_or_set(
        f"guide:{place_id}", workspace_service.PLACE_DETAILS_TTL,
        lambda: workspace_service.place_details_provider(place_id),
    )
    if not details or details.get("success") is False:
        raise HTTPException(503, detail="PLACE_GUIDE_UNAVAILABLE")
    try:
        from travel_agent.api.visitor_notes import visitor_notes
        notes = visitor_notes(details)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Visitor guide lookup failed")
        notes = []
    stories = {
        "B035301NFU": ("甲秀楼始建于明代万历年间。站在浮玉桥上看，三层楼阁建在南明河中的岩石上。再走近看白石柱与红色窗棂，楼上的长联记录了贵阳的山水和城市变迁。","中国天气网 · 贵州旅游","https://www.weather.com.cn/guizhou/gzly/lyjdjs/11/90903.shtml"),
        "B03530P3K2": ("黔灵山的弘福寺由赤松和尚于清康熙年间开创。喜欢古迹可以沿山路看摩崖石刻，再到钟楼找那口从大兴寺迁来的明代铜钟。","贵阳本地宝 · 弘福寺","https://gy.bendibao.com/jingdian/hongfusi/content/"),
        "B0FFF034T3": ("郎德苗寨位于雷山县。雷山山地多、平地少，苗族村寨依山而建。可以先从寨外看村落与山坡的关系，再走进寨子观察民居和公共空间。","文化和旅游部 · 雷山苗年之旅","https://zhuanti.mct.gov.cn/mmyghcyt2023/hjgn/detail/5020.html")
    }
    story = stories.get(place_id)
    photos = list(dict.fromkeys(url.replace("http://","https://",1) for url in details.get("photos") or []
                                if isinstance(url,str) and url.startswith(("https://","http://"))))
    return {"details": {**details,"photos":photos}, "source": details.get("source") or "amap_places",
            "story":dict(text=story[0],source=story[1],url=story[2]) if story else None,"visitor_notes": notes}


def _ensure_workspace(trip_id: str, values=None):
    from travel_agent.persistence import database
    user_id = database.current_user_id()
    if database.enabled() and user_id and not database.owns_session(trip_id, user_id):
        raise HTTPException(404, detail="TRIP_NOT_FOUND")
    try:
        return workspace_service.get(trip_id)
    except WorkspaceNotFound:
        if values is None:
            values = _snapshot_values(trip_id)
        itinerary = values.get("itinerary") or (values.get("final_plan") or {}).get("itinerary")
        if not itinerary or not itinerary.get("days"):
            raise HTTPException(404, detail="TRIP_NOT_FOUND")
        return workspace_service.seed(trip_id, itinerary.get("days") or [])


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PlanVersionConflict):
        return HTTPException(409, detail={"code": "PLAN_VERSION_CONFLICT", "message": str(exc)})
    if isinstance(exc, WorkspaceNotFound):
        return HTTPException(404, detail="TRIP_NOT_FOUND")
    return HTTPException(422, detail=str(exc))


def _status_for(days: list[Any], score: float) -> tuple[str, bool]:
    dates = [date.fromisoformat(day.date) for day in days if day.date]
    today = date.today()
    if dates and max(dates) < today:
        return "traveled", False
    ongoing = bool(dates and min(dates) <= today <= max(dates))
    return ("confirmed" if score >= 85 else "draft"), ongoing


def _snapshot_values(trip_id: str) -> dict[str, Any]:
    snapshot = get_compiled_graph().get_state({"configurable": {"thread_id": trip_id}})
    return snapshot.values if snapshot else {}


def _sync_workspace_itinerary(trip_id: str, summary_override: Optional[str] = None) -> None:
    """Keep the conversation graph's L0 itinerary aligned with workspace edits."""
    graph = get_compiled_graph()
    config = {"configurable": {"thread_id": trip_id}}
    snapshot = graph.get_state(config)
    if snapshot and snapshot.values:
        workspace_state = workspace_service.get(trip_id)
        values = snapshot.values
        history = workspace_state.history[-1] if workspace_state.history else {}
        edit_context = {
            "summary": summary_override or history.get("summary") or "用户手动编辑行程",
            "changed_items": [] if summary_override else history.get("changed_items") or [],
            "plan_version": workspace_state.plan_version,
        }
        try:
            from travel_agent.memory.memory_manager import MemoryManager

            MemoryManager().update_memory(
                trip_id, values.get("user_id") or trip_id,
                user_choice=edit_context["summary"], user_edit=edit_context,
            )
        except Exception:
            # The workspace version remains authoritative if optional memory
            # storage is unavailable; the graph state below still carries edits.
            pass
        last_user_edits = [*values.get("last_user_edits", []), edit_context][-20:]
        requirement = dict(values.get("travel_requirement") or {})
        for field in ("arrival","departure"):
            stop = next((i for day in workspace_state.days for i in day.items if i.activity==field and i.source=="transport"),None)
            if stop and requirement.get(field+"_mode") in ("飞机","火车"):
                requirement[field+"_terminal"] = dict(place_id=stop.place_id,name=stop.name,address=stop.location,
                    latitude=stop.latitude,longitude=stop.longitude,mode=requirement[field+"_mode"])
            elif not stop:
                requirement.pop(field+"_terminal",None)
        graph.update_state(config, {
            "travel_requirement":requirement,
            "itinerary": {"days": [day.model_dump() for day in workspace_state.days]},
            "last_user_edits": last_user_edits,
        })


@router.get("/trips")
def list_trips(user_id: str) -> dict[str, Any]:
    from travel_agent.persistence import database
    owner_id = database.current_user_id()
    if owner_id:
        user_id = owner_id

    if database.enabled():
        rows = database.list_sessions(user_id)
        ids = [row["session_id"] for row in rows]
        updated = {row["session_id"]: row["updated_at"].isoformat() for row in rows}
    else:
        ids = workspace_service.list_trip_ids()
        updated = {}
    trips = []
    pending = []
    for trip_id in ids:
        if database.enabled() and not database.owns_session(trip_id, user_id):
            continue
        values = _snapshot_values(trip_id)
        try:
            state = _ensure_workspace(trip_id, values)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            state = None
        if not state or not state.days:
            req = values.get("travel_requirement") or {}
            if values.get("stage") in {"selection", "researching", "research", "planning", "confirmation", "clarification", "region_confirmation"} and req.get("destination"):
                pending.append({"trip_id": trip_id, "city": req["destination"], "days": req.get("duration_days"),
                                "updated_at": updated.get(trip_id, "")})
            continue
        review = values.get("review_report") or {}
        score = float(review.get("score") or 0)
        review_passed = bool(review.get("passed"))
        status, ongoing = _status_for(state.days, score)
        if status == "confirmed" and not review_passed:
            status = "draft"
        destination = (values.get("travel_requirement") or {}).get("destination") or next((day.city for day in state.days if day.city), "行程")
        dates = [day.date for day in state.days if day.date]
        trips.append({
            "trip_id": trip_id, "city": destination, "days": len(state.days), "status": status,
            "ongoing": ongoing, "dates": f"{dates[0][5:]} - {dates[-1][5:]}" if dates else "日期待定",
            "score": round(score), "issues": len(review.get("issues") or []),
            "summary": "只读" if status == "traveled" else (f"质量 {round(score)}" if score else ("评审中" if review else "质量未知")),
            "updated_at": updated.get(trip_id, ""),
        })
    trips.sort(key=lambda row: row["updated_at"], reverse=True)
    trips.sort(key=lambda row: (0 if row["ongoing"] else 1, {"confirmed": 0, "draft": 1, "traveled": 2}[row["status"]]))
    return {"trips": trips, "pending": pending}


@router.delete("/trips/{trip_id}")
def delete_trip(trip_id: str) -> dict[str, str]:
    from travel_agent.persistence import database
    owner_id = database.current_user_id()
    if database.enabled() and owner_id and not database.owns_session(trip_id, owner_id):
        raise HTTPException(404, detail="TRIP_NOT_FOUND")
    workspace_service.delete(trip_id)
    graph = get_compiled_graph()
    try:
        delete_thread = getattr(graph.checkpointer, "delete_thread", None)
        if delete_thread:
            delete_thread(trip_id)
    except Exception:
        pass
    return {"status": "DELETED"}


@router.post("/trips/{trip_id}/copy")
def copy_trip(trip_id: str, request: CopyTripRequest) -> dict[str, Any]:
    from travel_agent.persistence import database
    owner_id = database.current_user_id()
    if database.enabled() and owner_id and not database.owns_session(trip_id, owner_id):
        raise HTTPException(404, detail="TRIP_NOT_FOUND")
    if owner_id:
        request.user_id = owner_id
    source_values = _snapshot_values(trip_id)
    new_id = f"trip-{uuid4().hex[:16]}"
    start = request.start_date or date.today().isoformat()
    state = workspace_service.clone(trip_id, new_id, start)
    if database.enabled():
        database.touch_session(new_id, request.user_id, "post_plan_feedback")
    if source_values:
        copied_values = copy.deepcopy(source_values)
        copied_values.update({
            "session_id": new_id, "user_id": request.user_id,
            "conversation_history": [], "stage": "post_plan_feedback",
            "current_node": "post_plan_feedback", "need_user_input": True,
            "itinerary": {"days": [day.model_dump(mode="json") for day in state.days]},
        })
        final_plan = dict(copied_values.get("final_plan") or {})
        final_plan["itinerary"] = copied_values["itinerary"]
        copied_values["final_plan"] = final_plan
        get_compiled_graph().update_state(
            {"configurable": {"thread_id": new_id}}, copied_values, as_node="final_output",
        )
    return {"trip_id": new_id, "plan_version": state.plan_version, "days": len(state.days)}


@router.get("/trips/{trip_id}/insight")
def trip_insight(trip_id: str) -> dict[str, Any]:
    from travel_agent.persistence import database
    owner_id = database.current_user_id()
    if database.enabled() and owner_id and not database.owns_session(trip_id, owner_id):
        raise HTTPException(404, detail="TRIP_NOT_FOUND")
    state = _ensure_workspace(trip_id)
    values = _snapshot_values(trip_id)
    memory = values.get("memory_context") or {}
    review = values.get("review_report") or {}
    strict = values.get("strict_evaluation") or {}
    intent = values.get("intent_result") or {}
    changes = state.history[-5:]
    route_rows = [row for rows in state.route_segments_by_day.values() for row in rows]
    real_routes = sum(1 for row in route_rows if row.status == "REAL_ROUTE")
    tool_history = values.get("tool_calls") or values.get("tool_results") or []
    if isinstance(tool_history, dict):
        tool_count = len(tool_history)
    elif isinstance(tool_history, list):
        tool_count = len(tool_history)
    else:
        tool_count = 0
    user_edits = values.get("last_user_edits") or []
    return {
        "intent": {"path": intent.get("route") or intent.get("intent") or values.get("current_node"), "confidence": intent.get("confidence"), "source": "本次记录"},
        "memory": {
            "l0": bool(values.get("travel_requirement")), "l1": len(user_edits),
            "l2": len(memory.get("episodic") or []), "l3": [row.get("statement") for row in memory.get("profile_statements") or []],
            "edits": user_edits[-10:],
            "source": "本次记录",
        },
        "tools": {"real_routes": real_routes, "estimated_routes": len(route_rows) - real_routes,
                  "candidate_count": len((values.get("selected_places") or {}).get("experiences") or []),
                  "calls_recorded": tool_count, "source": "本次记录"},
        "quality": {"reviewer": review.get("score"), "strict": strict.get("overall_score"), "issues": review.get("issues") or strict.get("improvement_actions") or [], "source": "本次记录"},
        "changes": [{"version": row.get("plan_version"), "summary": row.get("summary"), "items": row.get("changed_items") or []} for row in changes],
        "developer": {"plan_version": state.plan_version, "stage": values.get("stage"), "node": values.get("current_node"),
                      "trip_id": trip_id, "session_id": values.get("session_id"), "source": "本次记录"},
    }


@router.get("/imports/xhs")
def list_xhs_imports() -> dict[str, Any]:
    from travel_agent.persistence import database
    user_id = database.current_user_id()
    if not user_id or not database.enabled():
        return {"imports": []}
    return {"imports": database.list_xhs_imports(user_id)}


_PLACE_PATTERN = re.compile(r"([\u4e00-\u9fff]{2,12}(?:博物馆|公园|美术馆|艺术区|广场|长城|胡同|大街|寺|宫|山|海|街|巷|园|馆|城|塔|湖))")
_KNOWN_POIS = (
    "故宫博物院", "天坛公园", "颐和园", "八达岭长城", "慕田峪长城", "景山公园",
    "北海公园", "中国国家博物馆", "恭王府", "什刹海", "南锣鼓巷", "雍和宫",
    "孔庙和国子监博物馆", "圆明园", "北京环球度假区", "798艺术区", "前门大街", "鼓楼",
)


@router.post("/imports/xhs/parse")
def parse_xhs(request: XhsParseRequest) -> dict[str, Any]:
    content = request.content.strip()
    if not content:
        raise HTTPException(422, detail="请粘贴链接或笔记正文")
    plain = re.sub(r"https?://\S+", " ", content)
    if not plain.strip():
        raise HTTPException(422, detail={"code": "LINK_CONTENT_UNAVAILABLE", "message": "链接打不开或需要登录，请把正文也粘贴进来"})
    known = [name for name in _KNOWN_POIS if name in plain]
    names = list(dict.fromkeys(known + _PLACE_PATTERN.findall(plain)))[:20]
    if not names:
        raise HTTPException(422, detail={"code": "NO_PLACE_FOUND", "message": "没认出具体地点，请补充城市或地点名称"})
    city_match = re.search(r"(北京|上海|广州|深圳|成都|杭州|西安|重庆|南京|苏州|厦门|长沙|武汉|青岛)", plain)
    city = city_match.group(1) if city_match else ""
    source_url_match = re.search(r"https?://[^\s，,]+", content)
    source_url = source_url_match.group(0).rstrip("。；;）)") if source_url_match else ""
    places = []
    for name in names:
        matches = workspace_service.autocomplete(name, city)[:1]
        match = matches[0] if matches else {}
        places.append({
            "name": name, "note": next((line.strip() for line in plain.splitlines() if name in line), "")[:120],
            "matched": bool(match.get("place_id")), "checked": bool(match.get("place_id")),
            "place_id": match.get("place_id"), "city": city, "source": "用户粘贴",
            "source_url": source_url,
        })
    return {"import_id": f"xhs-{uuid4().hex[:16]}", "title": (plain.splitlines()[0] or "小红书笔记")[:40], "places": places}


@router.post("/imports/xhs/store")
def store_xhs(request: XhsStoreRequest) -> dict[str, Any]:
    from travel_agent.persistence import database
    owner_id = database.current_user_id()
    if owner_id:
        request.user_id = owner_id
    source_url_match = re.search(r"https?://[^\s，,]+", request.content)
    source_url = source_url_match.group(0).rstrip("。；;）)") if source_url_match else ""
    payload = {"places": request.places, "source": "user_paste", "source_url": source_url, "platform": "xiaohongshu"}
    if database.enabled():
        database.save_xhs_import(request.import_id, request.user_id, request.content, payload)
    try:
        from datetime import datetime, timezone
        from travel_agent.rag.ingestion.embedding_writer import write_chunks
        from travel_agent.rag.schemas import TravelGuideChunk

        now = datetime.now(timezone.utc).isoformat()
        chunks = [TravelGuideChunk(
            id=f"{request.import_id}::{index}",
            content=row.get("note") or request.content,
            summary=row.get("note") or f"用户导入的 {row.get('name', '')} 笔记",
            destination_city=row.get("city") or None,
            canonical_destination=row.get("city") or None,
            canonical_place_name=row.get("name") or None,
            guide_type="玩法笔记",
            activity_topics=[row.get("name")] if row.get("name") else [],
            source_type="小红书·用户粘贴",
            source_title=f"用户导入：{row.get('name') or request.import_id}",
            source_url=row.get("source_url") or source_url,
            collected_time=now,
            freshness_level="用户导入",
            quality_score=0.6,
            parent_document_id=request.import_id,
            chunk_index=index,
        ) for index, row in enumerate(request.places)]
        write_chunks(chunks)
    except Exception as exc:
        raise HTTPException(503, detail=f"已保存导入记录，但知识库索引暂不可用：{type(exc).__name__}")
    return {"status": "STORED", "import_id": request.import_id, "places": len(request.places)}


@router.get("/trips/{trip_id}/days")
def get_days(trip_id: str) -> dict[str, Any]:
    state = _ensure_workspace(trip_id)
    return {"days": [day.model_dump() for day in state.days], "plan_version": state.plan_version,
            "hotel_selection_status": state.hotel_selection_status, "selected_hotels_by_city": state.selected_hotels_by_city}


@router.get("/trips/{trip_id}/overview")
def get_trip_overview(trip_id: str, background_tasks: BackgroundTasks) -> dict[str, Any]:
    """One request for the P0 itinerary home, including map and history data."""
    _ensure_workspace(trip_id)
    state = workspace_service.get(trip_id)
    graph = get_compiled_graph()
    snapshot = graph.get_state({"configurable": {"thread_id": trip_id}})
    values = snapshot.values if snapshot else {}
    requirement = values.get("travel_requirement") or {}
    route_segments_by_day = {d.day_id: [segment.model_dump() for segment in state.route_segments_by_day[d.day_id]]
        for d in state.days if d.day_id in state.route_segments_by_day and
        workspace_service.routes_match(d,state.route_segments_by_day[d.day_id])}
    routes_pending = any((day.day_id or f"day_{day.day_number}") not in route_segments_by_day for day in state.days)
    if routes_pending and trip_id not in workspace_service._refreshing:
        workspace_service._refreshing.add(trip_id)
        background_tasks.add_task(workspace_service.refresh_routes, trip_id)

    final_plan = values.get("final_plan") or {}
    review = values.get("review_report") or {}
    strict_review = values.get("strict_evaluation") or {}
    score = review.get("score")
    if score is None:
        score = strict_review.get("overall_score") or 0

    alerts: list[dict[str, Any]] = []
    degraded = sum(
        1 for segments in route_segments_by_day.values()
        for segment in segments if segment.get("status") != "REAL_ROUTE" and "同一地点，无需交通" not in (segment.get("warning") or "")
    )
    if degraded:
        alerts.append({
            "id": "route-degraded", "type": "degraded",
            "text": f"{degraded} 段路线待核实或等待地点选择", "actionText": "查看",
        })
    reviewer_passed = bool(review.get("passed"))
    quality_status = "pass" if reviewer_passed else ("draft" if review else "unknown")
    if not reviewer_passed:
        issues = review.get("issues") or strict_review.get("improvement_actions") or []
        detail = f"：{issues[0]}" if issues else ("：尚无 Reviewer 结果" if not review else "")
        alerts.append({
            "id": "quality", "type": "quality", "text": f"评审 {round(float(score))} 分{detail}",
            "actionText": "看透视",
        })
    notes = list(final_plan.get("notes") or [])
    notes.extend(review.get("issues") or [])
    risk = next((note for note in notes if any(word in note for word in ("天气", "雨", "风险", "注意", "客流", "排队", "拥挤", "人流"))), None)
    if risk:
        alerts.append({"id": "risk", "type": "risk", "text": risk, "actionText": "查看"})
    alert_priority = {"error": 1, "degraded": 1, "offline": 1, "risk": 2, "quality": 3, "info": 4}
    alerts.sort(key=lambda row: alert_priority.get(row.get("type"), 4))

    dates = [day.date for day in state.days if day.date]
    destination = requirement.get("destination") or next((day.city for day in state.days if day.city), "行程")
    trip_status, ongoing = _status_for(state.days, float(score))
    if not reviewer_passed and trip_status == "confirmed":
        trip_status = "draft"
    return {
        "trip_id": trip_id,
        "title": f"{destination} {len(state.days)} 日游",
        "subtitle": f"{dates[0][5:]} - {dates[-1][5:]}" if dates else "",
        "status": trip_status,
        "ongoing": ongoing,
        "plan_version": state.plan_version,
        "quality": {
            "score": round(float(score)), "passed": reviewer_passed, "status": quality_status,
            "issues": review.get("issues") or strict_review.get("improvement_actions") or [],
        },
        "days": [day.model_dump(mode="json") for day in state.days],
        "route_segments_by_day": route_segments_by_day,
        "routes_pending": routes_pending,
        "ticket_legs": {f:{"mode":requirement[f+"_mode"],"time":requirement[f+"_time"]}
                       for f in ("arrival","departure") if requirement.get(f+"_mode") in ("飞机","火车") and requirement.get(f+"_time")},
        "alerts": alerts,
        "edit_trip_id": trip_id,
        "conversation_history": (values.get("conversation_history") or [])[values["edit_history_start"]:]
        if isinstance(values.get("edit_history_start"), int) and values.get("session_id")==trip_id else [],
        "latest_diff": values.get("latest_diff") or {},
        "changes": [
            {
                "plan_version": entry.get("plan_version"),
                "summary": entry.get("summary") or "行程已修改",
                "changed_items": entry.get("changed_items") or [],
                "can_undo": index == len(state.history) - 1,
            }
            for index, entry in enumerate(state.history)
        ],
    }


@router.get("/trips/{trip_id}/days/{day_id}")
def get_day(trip_id: str, day_id: str) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        return {"day": workspace_service.day(trip_id, day_id).model_dump(), "plan_version": workspace_service.get(trip_id).plan_version}
    except Exception as exc:
        raise _translate_error(exc)


@router.get("/places/autocomplete")
def autocomplete(q: str, city: str, latitude: Optional[float] = None, longitude: Optional[float] = None,
                 radius_meters: int = Query(20000, ge=100, le=50000)) -> dict[str, Any]:
    return {"results": workspace_service.autocomplete(q, city, latitude, longitude, radius_meters), "location_bias": city}


class TerminalSelection(VersionedMutation):
    leg: str
    place_id: str


@router.post("/trips/{trip_id}/terminals")
def select_terminal(trip_id: str, request: TerminalSelection):
    _ensure_workspace(trip_id)
    requirement = _snapshot_values(trip_id).get("travel_requirement") or {}
    try:
        state = workspace_service.select_terminal(trip_id,requirement,request.leg,request.place_id,
                                                  request.current_plan_version,request.request_id)
        _sync_workspace_itinerary(trip_id)
        return state.model_dump()
    except Exception as exc:
        raise _translate_error(exc)


@router.get("/places/terminals")
def terminals(city: str, mode: str, keyword: str = ""):
    kind = {"飞机":"airport","火车":"railway"}.get(mode)
    if not kind or not city.strip():
        raise HTTPException(422,detail="请先选择城市和交通方式")
    query = keyword.strip() or ("机场" if kind=="airport" else "火车站")
    rows = workspace_service.place_search_provider(query=query,location=city.strip(),place_type=kind,limit=25)
    if rows and rows[0].get("success") is False:
        raise HTTPException(503,detail="站点查询失败，请稍后重试")
    return {"results":[r for r in rows if r.get("place_id") and r.get("location") and kind in r.get("types",[])]}


@router.get("/places/stays-dining")
def stays_dining(city: str, kind: str, tier: str = "mid", keyword: str = "") -> dict[str, Any]:
    if kind not in {"hotel", "restaurant"} or tier not in {"budget", "mid", "upscale", "luxury"}:
        raise HTTPException(422, detail="INVALID_DISCOVERY_FILTER")
    try:
        results = workspace_service.discover_stays_and_dining(city, kind, tier, keyword, report_failure=True)
    except PlaceRejected as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    return {"results": results, "city": city}


@router.get("/places/{place_id}")
def place_details(place_id: str) -> dict[str, Any]:
    try:
        return workspace_service.place_details(place_id)
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/days/{day_id}/preview-insert")
@router.post("/trips/{trip_id}/days/{day_id}/insert-poi")
def preview_insert(trip_id: str, day_id: str, request: InsertPoiRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        return workspace_service.preview_insert(trip_id, day_id, request.model_dump())
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/apply-patch")
def apply_patch(trip_id: str, request: ApplyPatchRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        result = workspace_service.apply_patch(trip_id, request.patch_id, request.current_plan_version, request.request_id)
        # Keep LangGraph L0 state synchronized; workspace remains the version authority.
        _sync_workspace_itinerary(trip_id)
        return result
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/days/{day_id}/reorder")
def reorder_day(trip_id: str, day_id: str, request: ReorderDayRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        result = workspace_service.reorder_day(
            trip_id, day_id, request.ordered_item_ids,
            request.current_plan_version, request.request_id,
        )
        _sync_workspace_itinerary(trip_id)
        return result
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/days/{day_id}/preview-reorder")
def preview_reorder(trip_id: str, day_id: str, request: ReorderDayRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        return workspace_service.preview_reorder(
            trip_id, day_id, request.ordered_item_ids,
            request.current_plan_version, request.request_id,
        )
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/days/{day_id}/items/{item_id}/lock")
def set_item_lock(trip_id: str, day_id: str, item_id: str, request: ItemLockRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        result = workspace_service.set_item_lock(
            trip_id, day_id, item_id, request.locked,
            request.current_plan_version, request.request_id,
        )
        _sync_workspace_itinerary(trip_id)
        return result
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/days/{day_id}/items/{item_id}/delete")
def delete_item(trip_id: str, day_id: str, item_id: str, request: DeleteItemRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        result = workspace_service.delete_item(
            trip_id, day_id, item_id,
            request.current_plan_version, request.request_id,
        )
        _sync_workspace_itinerary(trip_id)
        return result
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/rollback-patch")
def rollback_patch(trip_id: str, request: RollbackRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        state = workspace_service.rollback(trip_id, request.plan_version)
        _sync_workspace_itinerary(trip_id, "用户撤销了最近一次行程修改")
        return {
            "status": "ROLLED_BACK", "plan_version": state.plan_version,
            "days": [day.model_dump(mode="json") for day in state.days],
        }
    except Exception as exc:
        raise _translate_error(exc)


@router.get("/trips/{trip_id}/hotel-candidates")
def hotel_candidates(trip_id: str) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    rows = workspace_service.hotel_candidates(trip_id)
    state = workspace_service.get(trip_id)
    return {"hotel_candidates_by_city": rows, "hotel_selection_status": state.hotel_selection_status,
            "plan_version": state.plan_version}


@router.post("/trips/{trip_id}/hotels/select")
def select_hotel(trip_id: str, request: HotelSelectionRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        state = workspace_service.select_hotel(trip_id, request.city, request.place_id,
                                               request.current_plan_version, request.request_id)
        _sync_workspace_itinerary(trip_id)
        return state.model_dump()
    except Exception as exc:
        raise _translate_error(exc)


@router.get("/trips/{trip_id}/days/{day_id}/meals/{item_id}")
def meal_options(trip_id: str, day_id: str, item_id: str, keyword: str = ""):
    _ensure_workspace(trip_id)
    try:
        return workspace_service.meal_options(workspace_service.day(trip_id,day_id),item_id,keyword)
    except (PlaceRejected, WorkspaceNotFound) as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/restaurants/select")
def select_restaurant(trip_id: str, request: RestaurantSelectionRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        state = workspace_service.select_restaurant(trip_id, request.city, request.place_id, request.meal,
                                                    request.current_plan_version, request.request_id, request.day_id, request.item_id)
        _sync_workspace_itinerary(trip_id)
        return state.model_dump()
    except Exception as exc:
        raise _translate_error(exc)


@router.post("/trips/{trip_id}/hotels/use-recommended")
def use_recommended(trip_id: str, request: UseRecommendedHotelsRequest) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    try:
        return workspace_service.use_recommended(trip_id, request.cities, request.current_plan_version,
                                                 request.request_id).model_dump()
    except Exception as exc:
        raise _translate_error(exc)


@router.get("/trips/{trip_id}/days/{day_id}/routes")
def routes(trip_id: str, day_id: str) -> dict[str, Any]:
    _ensure_workspace(trip_id)
    return {"route_segments": workspace_service.routes(trip_id, day_id), "plan_version": workspace_service.get(trip_id).plan_version}


class PlaceAlternativesRequest(BaseModel):
    city: str
    plan_version: int
    hotels: list[str] = []
    lunch: list[str] = []
    dinner: list[str] = []


@router.post("/trips/{trip_id}/place-alternatives")
def apply_place_alternatives(trip_id: str, request: PlaceAlternativesRequest):
    _ensure_workspace(trip_id)
    try:
        state = workspace_service.apply_place_alternatives(trip_id, request.city, request.plan_version,
            {key: getattr(request, key) for key in ("hotels", "lunch", "dinner")})
        _sync_workspace_itinerary(trip_id)
        return state.model_dump(mode="json")
    except Exception as exc:
        raise _translate_error(exc)
