"""Narrow one region to a single outing without replacing unrelated days."""
import re

from pydantic import BaseModel
from travel_agent.place_policy import permitted
from travel_agent.graph.day_edits import normalized


class Outing(BaseModel):
    kaili_day: int | None = None
    release_days: list[int] = []
    return_city: str = ""


def message_text(state):
    return re.sub(r"\s+", "", state.get("user_message") or "").replace("朗德", "郎德")


def outing_scope(state, research, trip):
    text = message_text(state)
    if "凯里有多天安排" in (state.get("pending_response") or "") and not re.search(r"第.{1,2}天|[Dd]\d",text):
        previous=[m["content"] for m in state.get("conversation_history",[]) if m.get("role")=="user"]
        if len(previous)>1:
            text=previous[-2].replace("朗德","郎德")+"，"+text
    def day_number(m):
        return str("零一二三四五六七八九十".index(m[1])) if not m[1].isdigit() else m[1]
    text = re.sub(r"第([一二三四五六七八九十])天", lambda m: "第"+day_number(m)+"天", text)
    mentions = re.findall(r"(?:第(\d+)天|[dD](\d+))([^，。；！]*?)(?=第\d+天|[dD]\d+|[，。；！]|$)", text)
    days = [int(a or b) for a,b,part in mentions if re.search("凯里|郎德",part) and not re.search("不去凯里|离开凯里",part)]
    release = [int(a or b) for a,b,part in mentions if re.search("重新|重排|贵阳|另排|改回|不去凯里",part) and not re.search("郎德|去凯里玩",part)]
    result = Outing(kaili_day=days[0] if days else None, release_days=release)
    llm = getattr(research, "_llm", None)
    if llm and mentions and (not days or len(mentions)>len(days)+len(release)):
        try:
            days_info = [(d.day_number,d.city,[i.name for i in d.items if i.activity=="attraction"]) for d in trip.days]
            parsed = llm.with_structured_output(Outing, method="function_calling").invoke([
                ("system","从用户指令提取保留的凯里出游日、其他明确需要重排的日期、重排目的城市。不要把天数当日期。未指定就留空。"),
                ("human",f"原安排 {days_info}。用户要求 {text}")])
            explicit = {int(a or b) for a,b,_ in mentions}
            if not days and parsed.kaili_day in explicit and parsed.kaili_day not in release:
                result.kaili_day = parsed.kaili_day
            result.release_days = sorted(set(release) | (set(parsed.release_days) & explicit))
            if parsed.return_city and parsed.return_city in text:
                result.return_city = parsed.return_city
        except Exception:
            pass
    return result



def parse_edit(state):
    message = message_text(state)
    if re.search("对调|互换|交换|怎么样|多久|多少|为什么|查询|看看|天气|是否",message):
        return None
    if "凯里有多天安排" in (state.get("pending_response") or "") and re.fullmatch(r"(是的?|好的?|对|确认|可以|只去一天)[。！]?",message):
        return "凯里","郎德苗寨景区"
    if "郎德" in message and not re.search("吗[？?]?$|[？?]$",message) and re.search(r"第.{1,2}天|[Dd]\d",message) and not re.search("不去郎德|不要郎德|不想去郎德|排除郎德",message):
        if "凯里" in message or "千户" in message or "凯里" in str(state.get("itinerary") or ""):
            return "凯里","郎德苗寨景区"
    prior = state.get("pending_response") or ""
    if ("郎德" in prior and "凯里" in prior and re.search(r"(?:只|仅).{0,5}(?:一|1)天",message)
            and re.search(r"凯里|第.{1,2}天",message) and not re.search("不去郎德|不要郎德|不去凯里|取消",message)):
        return "凯里","郎德苗寨景区"
    if "凯里有多天安排" in prior and re.search(r"只.{0,6}(一|1)天",message) and not re.search("不要|不去郎德", message):
        return "凯里","郎德苗寨景区"
    if "请确认苗寨名称" in prior and re.fullmatch(r"(?:是|就去|确认)?郎德苗寨(?:景区)?[。！]?", message):
        return "凯里", "郎德苗寨景区"
    if re.search(r"不去郎德|排除郎德|不想去郎德", message):
        return None
    if re.search("推荐吗|怎么样|够吗|是否|吗[？?]?$|不去凯里|取消凯里", message):
        return None
    if "凯里" in message or ("郎德" in message and "千户" in message):
        if "凯德苗寨" in message:
            return "凯里", "?"
        if "郎德" in message and re.search(r"只|一天|1天|千户|第.{1,2}天|[Dd]\d",message):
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
    scope = outing_scope(state, research, trip)
    text = message_text(state)
    if re.search("不动|保持不变|仅改|只改|对调|互换",text) and len([d for d in trip.days if (d.city or "").startswith("凯里")])>1:
        return reply("只替换当天景点还是把凯里压缩为一天？请确认可重排的日期。原行程未改。")
    if re.search(r"第\d+天(?:去|改去|改成|回)(?!凯里|郎德|贵阳|雷山|下司|西江)[一-龥]{2}",normalized(text)):
        return reply("请确认各天目的地，这次不会默认把其他城市改成贵阳。原行程未改。")
    if scope.return_city and scope.return_city.removesuffix("市区").removesuffix("市") not in ("贵阳","凯里"):
        return reply("请确认腾出的日期改去哪个城市，原行程未改。")
    if any(n not in {d.day_number for d in trip.days} for n in [*scope.release_days, scope.kaili_day] if n is not None):
        return reply("你指定的日期超出了这次行程，请核对天数。原行程未改。")
    def kaili(d):
        return (d.city or "").startswith("凯里") or any(
            (x.region or "").startswith("凯里") or re.search("千户苗寨|郎德苗寨|下司古镇",x.name or x.location)
            for x in d.items)
    affected = [d for d in trip.days if kaili(d) or d.day_number in scope.release_days or d.day_number == scope.kaili_day]
    if set(map(int,re.findall(r"第(\d+)天", normalized(text)))) - set(scope.release_days) - {scope.kaili_day}:
        return reply("有日期未能匹配到具体安排，请逐日说明目的地。原行程未改。")
    if scope.kaili_day and scope.kaili_day in scope.release_days:
        return reply("同一天同时指定保留和重排，请确认哪天去郎德。原行程未改。")
    if len(affected)>1 and "凯里有多天安排" not in (state.get("pending_response") or "") and not re.search(r"(?:只|仅|就|留|压缩|缩到|改成).{0,10}(?:1|一)天|凯里(?:玩|去|待)?(?:1|一)天|请确认苗寨名称", text+(state.get("pending_response") or "")) and not scope.release_days:
        return reply("凯里有多天安排。要只保留一天游郎德苗寨，其余日期改在贵阳吗？请回复具体日期和天数。原行程未改。")
    if not affected:
        return reply("未找到原行程中的凯里日程，请告诉我想把第几天改成郎德苗寨。原行程未改。")
    if len(affected)>1 and "贵阳" not in text and not any((d.city or "").startswith("贵阳") or any((x.region or "").startswith("贵阳") for x in d.items) for d in trip.days):
        return reply("凯里只保留一天后，其余日期想改去哪里？原行程未改。")
    if any(x.user_locked and x.activity not in ("hotel","breakfast","arrival","departure") and x.name!=target for d in affected for x in d.items):
        return reply("改动日期含已锁定的景点或餐厅，请先解锁再调整。原行程未改。")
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
    eligible = [d for d in affected if d.day_number not in scope.release_days or d.day_number == scope.kaili_day]
    keep = next((d for d in eligible if d.day_number == scope.kaili_day), None)
    if not keep and eligible:
        keep = next((d for d in eligible if not d.departure_cutoff and d.day_number != 1), eligible[0])
    if not keep:
        return reply("请指定哪一天去郎德苗寨。原行程未改。")
    if len(affected)==1 and kaili(keep) and [i.name for i in keep.items if i.activity=="attraction"]==[target]:
        return reply("目前凯里已经只留一天，景点只有郎德苗寨。没有重复修改。")
    used={x.name or x.location.split(" (")[0] for d in trip.days if d not in affected for x in d.items}
    options=[p for p in (state.get("research_result") or {}).get("experiences",[]) if
             p.get("region") in ("贵阳","贵阳市","贵阳市区") and p.get("type")=="landmark" and
             p.get("place_id") and "贵阳市" in (p.get("address") or "") and permitted(req,p)]
    if len(affected)>1:
        from travel_agent.place_policy import LANDMARKS
        def enough():
            return len({p["name"] for p in options} - used) >= (len(affected)-1)*3
        for name in LANDMARKS["贵阳市"]:
            if enough(): break
            if name not in used and permitted(req,dict(name=name)) and not any(p["name"]==name for p in options):
                anchor = lookup(name,"贵阳")
                if anchor:
                    options.append(anchor)
        for category,tag in (("公园","nature"),("古街","architecture"),("步行街","local_life")):
            if enough(): break
            for place in research._experience_worker(req,tag,category,None,limit=4,region="贵阳"):
                row = place.model_dump()
                if row.get("place_id") and "贵阳市" in (row.get("address") or "") and row["name"] != category and permitted(req,row):
                    options.append(row)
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
        extras = {} if day is keep else {p["name"]:p for p in options if p["name"] not in used}
        from math import hypot
        def extra_rank(p):
            distance = 50
            if all(i.get(k) is not None for i in (choice,p) for k in ("latitude","longitude")):
                distance = hypot((p["latitude"]-choice["latitude"])*111,(p["longitude"]-choice["longitude"])*96)
            return distance + (3 if p.get("type")==choice.get("type") else 0) - float(p.get("rating") or 0)*0.3
        pool = sorted(extras.values(),key=extra_rank)
        built=planner._build_day(day.day_number,area,req,pool,[],[],[],"TRANSIT",[choice])
        hotel = trip.selected_hotels_by_city.get(built.city)
        if hotel:
            service._lock_hotel_nodes(trip.model_copy(update={"days":[built]}),built.city,hotel)
        if day is keep:
            built.items=[i for i in built.items if i.activity!="shopping"]
        if not any(x.activity=="attraction" and x.place_id==choice["place_id"] for x in built.items):
            return reply(f"第{day.day_number}天可用时间不足，原行程未改。")
        if any(i.conflict_reason and i.activity=='departure' for i in built.items) or any(
            not any(j.activity==i.activity and j.place_id==i.place_id and j.time==i.time for j in built.items)
            for i in day.items if i.activity in ("arrival","departure") or i.user_locked):
            return reply(f"第{day.day_number}天的班次或锁定安排有冲突，原行程未改。")
        built.day_id,built.date=day.day_id,day.date
        names = [i.name or i.location for i in built.items if i.activity=="attraction"]
        used.update(names)
        changes.append(dict(action="UPDATE",day=day.day_number,name=" → ".join(names),city=area))
        new.extend([choice]+[extras[n] for n in names if n in extras])
        trip.days[trip.days.index(day)]=built
    if sum(kaili(d) for d in trip.days)!=1 or any("千户苗寨" in (i.name or i.location) for d in trip.days for i in d.items):
        return reply("复核时发现仍有凯里行程冲突，原行程未改。")
    data={"days":[d.model_dump() for d in trip.days]}
    saved=service.apply_chat_plan(state["session_id"],data["days"],expected_version=trip.plan_version)
    if saved.plan_version==trip.plan_version:
        return reply("当前行程已经符合要求，没有重复修改。")
    summary="\n".join(f"第{x['day']}天 · {x['city']}：{x['name']}" for x in changes)
    result=reply("凯里只留一天，西江千户苗寨已排除。\n"+summary+"。\n郎德苗寨在雷山县。请确认跨县交通和调整后的住宿、用餐。")
    preserved=[p for p in (state.get("selected_places") or {}).get("experiences",[]) if
               p.get("region") not in ("凯里","凯里市") and permitted(req,p)]
    result.update(itinerary=data,final_plan={**(state.get("final_plan") or {}),"itinerary":data},
                  travel_requirement=req.model_dump(),selected_places={**(state.get("selected_places") or {}),"experiences":preserved+new},
                  latest_diff={"plan_version":saved.plan_version,"changed_items":changes,"warnings":[]})
    return result
