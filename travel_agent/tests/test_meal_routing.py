from travel_agent.workspace.service import WorkspaceService
from travel_agent.schemas.itinerary import ItineraryItem, DayPlan


def node(activity,name,x=None):
    return ItineraryItem(city="贵阳市",activity=activity,name=name,location=name,reason="test",
        time="12:00",duration_minutes=45,place_id=name if x else None,latitude=26.5 if x else None,longitude=x)


def test_airport_bridge_and_targeted_meal():
    s=WorkspaceService()
    days=[DayPlan(day_number=j,city="贵阳市",items=[
        node("lunch","午餐待定"),node("attraction","甲秀楼",106.71),node("dinner","晚餐待定"),node("hotel","福朋喜来登酒店",106.74)]) for j in (1,2)]
    s.seed("meal",days)
    for _ in range(2):
        state=s.ensure_arrival("meal",dict(arrival_time="09:00",arrival_mode="飞机"))
    d=state.days[0]
    assert [(a.name,b.name) for a,b in s.route_pairs(d)]==[("贵阳龙洞堡国际机场","甲秀楼"),("甲秀楼","福朋喜来登酒店")]
    s.place_details_provider=lambda pid:dict(name=pid,city="贵阳",address="贵阳市",latitude=26.5,longitude=106.72,types=["restaurant"])
    def route(origin,destination,**kw):
        points=[dict(lng=float(p.split(",")[0]),lat=26.5) for p in (origin,destination)]
        return dict(duration_minutes=12,polyline=points,distance_meters=1000)
    s.route_provider=route
    slot=state.days[1].items[2]
    for v,name in enumerate(["但家香酥鸭","替换餐厅"],1):
        state=s.select_restaurant("meal","贵阳市",name,"dinner",v,str(v),"day_2",slot.item_id)
        assert state.days[1].items[2].name==name
        assert state.days[0].items[3].name=="晚餐待定"
        assert len(state.route_segments_by_day["day_2"])==2
        assert state.route_segments_by_day["day_2"][-1].from_item_id==slot.item_id


def test_route_detour_first():
    s=WorkspaceService()
    day=DayPlan(day_number=1,city="贵阳市",items=[node("attraction","甲秀楼",106.71),
        node("lunch","午餐待定"),node("hotel","酒店甲",106.74)])
    s.place_search_provider=lambda **kw:[dict(place_id=name,name=name,rating=rating,location=dict(lat=26.5,lng=x))
        for name,rating,x in [("远",5,106.9),("沿途",4.6,106.72),("咖啡店",5,106.71),("伴手礼",5,106.71)]]
    rows=s.meal_options(day,day.items[1].item_id,"")["results"]
    assert len(rows)==2
    assert rows[0]["name"]=="沿途" and rows[0]["detour_km"]==0
