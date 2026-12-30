"""Narrow one region to a single outing without replacing unrelated days."""
import re

from travel_agent.place_policy import permitted


def parse_edit(state):
    message = re.sub(r"\s+", "", state.get("user_message") or "")
    prior = state.get("pending_response") or ""
    if "请确认苗寨名称" in prior and re.fullmatch(r"(?:是|就去|确认)?郎德苗寨(?:景区)?[。！]?", message):
        return "凯里", "郎德苗寨景区"
    if re.search(r"不去郎德|排除郎德|不想去郎德", message):
        return None
    match = re.search(r"(凯里|贵阳)(?:市区|市)?(?:只|就|留|安排|玩|待|去|游|住|停留|给我安排|玩儿)*(?:1|一)天", message)
    if not match or re.search("推荐吗|怎么样|够吗|是否", message):
        return None
    if "凯德苗寨" in message and match[1] == "凯里":
        return match[1], "?"
    if "郎德" in message and match[1] == "凯里" and re.search("只去|只想去|只玩|仅去|不去.{0,3}千户", message):
        return "凯里", "郎德苗寨景区"
    return None


def edit(state, service, research, planner, req):
    region, target = parse_edit(state)
    def reply(text):
        return dict(stage="post_plan_feedback", current_node="region_edit", need_user_input=True,
                    pending_response=text, latest_diff={}, conversation_history=[dict(role="assistant", content=text)])
    if target == "?":
        return reply("请确认苗寨名称。未查到同名的凯德苗寨。你指的是雷山县的郎德苗寨景区吗？回复“郎德苗寨”即可将凯里压缩至一天、只游郎德，排除西江千户苗寨。原行程未改。")
    trip = service.get(state["session_id"])
    affected = [d for d in trip.days if d.city in ("凯里", "凯里市") or any(
        x.region in ("凯里", "凯里市") or "千户苗寨" in (x.name or x.location) for x in d.items)]
    if not affected:
        return reply("未找到原行程中的凯里日程，请告诉我想把第几天改成郎德苗寨。原行程未改。")
    if len(affected)>1 and not any(d.city in ("贵阳","贵阳市") for d in trip.days):
        return reply("凯里只保留一天后，其余日期想改去哪里？原行程未改。")
    if any(x.user_locked and x.activity=="attraction" and x.name!=target for d in affected for x in d.items):
        return reply("凯里有已锁定的其他景点，请先解锁再调整。原行程未改。")
    req.duration_days=len(trip.days)
    req.excluded_places=list(dict.fromkeys([*req.excluded_places,"千户苗寨"]))
    req.requested_places=[p for p in req.requested_places if "千户苗寨" not in p and p!="凯德苗寨"]
    if not permitted(req,dict(name=target)):
        return reply("郎德苗寨与已有排除条件冲突，请确认偏好。原行程未改。")
    if target not in req.requested_places:
        req.requested_places.append(target)
    def lookup(name, area):
        rows=research._experience_worker(req,"landmark",name,None,limit=4,region=area)
        return next((p.model_dump() for p in rows if p.name==name and p.place_id and
                     p.latitude is not None and p.longitude is not None and
                     ("雷山县" if area=="凯里" else "贵阳市") in (p.address or "")),None)
    poi=lookup(target,region)
    if not poi:
        return reply("暂未核实郎德苗寨的准确位置。未用其他苗寨替代，原行程未改。")
    poi.update(duration_minutes=180,advantages=["雷山县郎德镇，需单独预留凯里往返交通时间"])
    keep=next((d for d in affected if not d.departure_cutoff and not (d.day_number==1 and req.arrival_time)),affected[0])
    if len(affected)==1 and [i.name for i in keep.items if i.activity=="attraction"]==[target]:
        return reply("目前凯里已经只留一天，景点只有郎德苗寨。没有重复修改。")
    used={x.name or x.location.split(" (")[0] for d in trip.days if d not in affected for x in d.items}
    options=[p for p in (state.get("research_result") or {}).get("experiences",[]) if
             p.get("region") in ("贵阳","贵阳市","贵阳市区") and p.get("type")=="landmark" and
             p.get("place_id") and "贵阳市" in (p.get("address") or "") and permitted(req,p)]
    changes=[]
    new=[]
    for day in affected:
        area="凯里" if day is keep else "贵阳"
        choice=poi if day is keep else next((p for p in options if p["name"] not in used),None)
        if not choice:
            for name in ("甲秀楼","黔灵山公园","青云市集","花溪公园"):
                if name not in used and permitted(req,dict(name=name)):
                    choice=lookup(name,area)
                    if choice: break
        if not choice:
            return reply("没有找到符合偏好且不重复的贵阳景点，原行程未改。")
        used.add(choice["name"])
        built=planner._build_day(day.day_number,area,req,[],[],[],[],"TRANSIT",[choice])
        if day is keep:
            built.items=[i for i in built.items if i.activity!="shopping"]
        if not any(x.activity=="attraction" and x.place_id==choice["place_id"] for x in built.items):
            return reply(f"第{day.day_number}天可用时间不足，原行程未改。")
        built.day_id,built.date=day.day_id,day.date
        changes.append(dict(action="UPDATE",day=day.day_number,name=choice["name"]))
        new.append(choice)
        trip.days[trip.days.index(day)]=built
    data={"days":[d.model_dump() for d in trip.days]}
    saved=service.apply_chat_plan(state["session_id"],data["days"],expected_version=trip.plan_version)
    if saved.plan_version==trip.plan_version:
        return reply("当前行程已经符合要求，没有重复修改。")
    summary="、".join(f"第{x['day']}天去{x['name']}" for x in changes)
    result=reply("行程已更新。"+summary+"。凯里只保留一天，不去西江千户苗寨。郎德位于雷山县，跨县交通和改动日期的住宿、用餐需重新确认。")
    preserved=[p for p in (state.get("selected_places") or {}).get("experiences",[]) if
               p.get("region") not in ("凯里","凯里市") and permitted(req,p)]
    result.update(itinerary=data,final_plan={**(state.get("final_plan") or {}),"itinerary":data},
                  travel_requirement=req.model_dump(),selected_places={"experiences":preserved+new},
                  latest_diff={"changed_items":changes,"warnings":[]})
    return result
