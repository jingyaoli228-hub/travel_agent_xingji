from travel_agent.agents.planner_agent import PlannerAgent, _hhmm_to_minutes
from travel_agent.schemas.travel_requirement import TravelRequirement
from travel_agent.schemas.research_result import ResearchResult


def plan(**fields):
    req = TravelRequirement(destination="贵阳", duration_days=2, num_travelers=2, **fields)
    candidates = [{"name": name, "location": name, "type":"landmark", "duration_minutes":60}
                  for name in ["某咖啡厅", "黔灵山公园", "甲秀楼"]]
    planner = PlannerAgent.__new__(PlannerAgent)
    planner._llm = None
    return planner.run(req, {"experiences": candidates}, ResearchResult())[0].days


def test_arrival_departure(stub_external_calls):
    first, last = plan(arrival_time="13:30", arrival_mode="飞机", departure_time="16:00", departure_mode="火车")
    assert all(_hhmm_to_minutes(i.time) >= 870 for i in first.items)
    assert all(_hhmm_to_minutes(i.time) + i.duration_minutes <= 870 for i in last.items)
    for day in (first,last):
        assert any(i.activity == "attraction" for i in day.items)
        assert not any("咖啡" in i.location for i in day.items)


def test_kaili_flight_after_hotel_selection(stub_external_calls):
    from types import SimpleNamespace
    from travel_agent.workspace.service import WorkspaceService
    from travel_agent.place_policy import city_pair
    pair = city_pair("贵阳市区和凯里")
    assert pair == ["贵阳", "凯里"]
    req = TravelRequirement(destination="贵州", region_preferences=pair, region_split_confirmed=True,
        duration_days=4, num_travelers=2, departure_mode="飞机", departure_time="18:30")
    req.apply_defaults()
    planner = PlannerAgent.__new__(PlannerAgent)
    planner._llm = None
    pool = [dict(name=n,location=n,type="landmark",region=pair[i//2],duration_minutes=t)
            for i,(n,t) in enumerate([("甲秀楼",60),("黔灵山公园",90),("下司古镇",120),("西江千户苗寨",240)])]
    trip = planner.run(req, {"experiences":pool}, ResearchResult())[0]
    WorkspaceService._lock_hotel_nodes(trip,"凯里市",SimpleNamespace(name="酒店",place_id="id",latitude=26,longitude=107))
    assert "西江千户苗寨" in str(trip.days[2].items)
    last = trip.days[3]
    assert last.departure_cutoff == "15:30" and "下司古镇" in str(last.items)
    assert all(_hhmm_to_minutes(x.time)+x.duration_minutes <= 930 for x in last.items)
    assert last.items[-1].activity not in ("hotel", "return_to_hotel")


def test_estimated_and_default(stub_external_calls):
    first,last = plan(arrival_time="14:10", arrival_mode="预计时间", departure_time="13:00", departure_mode="飞机")
    assert first.items and first.items[0].time >= "14:10"
    assert all(_hhmm_to_minutes(i.time) + i.duration_minutes <= 600 for i in last.items)
    for day in plan():
        assert day.items[0].activity == "breakfast"
        assert any(i.activity == "attraction" for i in day.items)


def test_confirmed_flight_and_train(monkeypatch):
    from travel_agent.agents import planner_agent
    from travel_agent.workspace.service import WorkspaceService
    from travel_agent.tools.amap_places import terminal_kind
    assert terminal_kind(dict(typecode="150200",name="贵阳北站"))=="railway"
    assert not terminal_kind(dict(typecode="150202",name="贵阳北站(进站口)"))
    assert terminal_kind(dict(typecode="150104",name="龙洞堡机场T2航站楼"))=="airport"
    monkeypatch.setattr(planner_agent,"_route",lambda *args:dict(available=True,duration_minutes=28,label="打车"))
    for mode,place,deadline in [("飞机","贵阳龙洞堡国际机场","16:30"),("火车","贵阳北站","17:45")]:
        point=dict(place_id="p",name=place,latitude=26.55,longitude=106.7,mode=mode,address="贵阳市")
        req=TravelRequirement(destination="贵阳",duration_days=2,arrival_mode=mode,arrival_time="08:30",
            departure_mode=mode,departure_time="18:30",arrival_terminal=point,departure_terminal=point)
        planner=PlannerAgent.__new__(PlannerAgent)
        def day(n):
            return planner._build_day(n,"贵阳",req,[dict(name="甲秀楼",type="landmark",location="甲秀楼",latitude=26.57,longitude=106.72,place_id="a",duration_minutes=60)],[],[],[],"TRANSIT")
        first,last=day(1),day(2)
        assert first.items[0].activity=="arrival" and first.items[0].name==place
        end=last.items[-1]
        assert end.time==deadline and end.activity=="departure" and end.name==place
        assert end.transport_duration_minutes==28 and end.user_locked
        assert WorkspaceService.route_pairs(last)[-1][0].name=="甲秀楼"
        assert not any(i.activity=="return_to_hotel" for i in last.items)


def test_existing_ticket_and_hotel_replacement():
    from travel_agent.workspace.service import WorkspaceService,PlaceRejected
    import pytest
    s=WorkspaceService()
    s.seed("test-36",[dict(day_number=1,city="贵阳市",items=[dict(activity="attraction",time="10:00",
        location="甲秀楼",name="甲秀楼",latitude=26.57,longitude=106.72,duration_minutes=60,reason="test",place_id="a")])])
    s.place_details_provider=lambda pid:dict(types=["railway"] if pid=="train" else ["lodging"],
        name=pid,address="贵阳市",latitude=26.58,longitude=106.71)
    s.route_provider=lambda **kwargs:dict(success=True,polyline=[dict(lat=float(p.split(",")[1]),lng=float(p.split(",")[0]))
        for p in (kwargs["origin"],kwargs["destination"])],duration_minutes=12)
    for v in (1,2):
        state=s.select_hotel("test-36","贵阳市",str(v),v,str(v))
        assert [i.name for i in state.days[0].items if i.activity=="hotel"]==[str(v)]*2
    with pytest.raises(PlaceRejected):
        s.select_terminal("test-36",dict(departure_mode="飞机",departure_time="18:30"),"departure","train",3,"bad")
    assert s.get("test-36").plan_version==3


def test_terminal_route_recovers_from_throttle(monkeypatch):
    from travel_agent.tools import amap_routes
    from unittest.mock import Mock
    monkeypatch.setattr(amap_routes,"get_settings",lambda:Mock(amap_web_service_key="test"))
    calls=[]
    def fake(*args,**kwargs):
        calls.append(1)
        response=Mock()
        response.json.return_value=({"status":"0","infocode":"10021"} if len(calls)==1 else
            {"status":"1","route":{"paths":[{"distance":"1000","cost":{"duration":"120"},"steps":[]}]}})
        return response
    monkeypatch.setattr(amap_routes,"_amap_get",fake)
    monkeypatch.setattr(amap_routes.time,"sleep",lambda *_:None)
    result=amap_routes.calculate_route.invoke(dict(origin="106.7,26.5",destination="106.8,26.5",mode="DRIVE"))
    assert len(calls)==2 and result["duration_minutes"]==2
