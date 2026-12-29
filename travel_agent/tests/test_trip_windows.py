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
