from uuid import uuid4
from unittest.mock import Mock
from travel_agent.agents import research_agent
from travel_agent.api.chat_stream import _stream_turn
from travel_agent.api.chat import _config_for
from travel_agent.api.workspace import workspace_service
from travel_agent.graph.workflow import get_compiled_graph
from travel_agent.place_policy import permitted, visit_score
from travel_agent.schemas.travel_requirement import TravelRequirement


def test_backup_map_requires_attraction():
    for name in ("贵阳-红水河公路","贵阳·佳境天城","Guiyang"):
        assert visit_score(dict(place_id="photon:1", name=name),"local_life") < 0
    assert visit_score(dict(place_id="osm:1",name="黔灵山公园"),"landmark") > 0


def test_rank_and_chat(monkeypatch, no_llm):
    req=TravelRequirement(destination="贵州",duration_days=4,num_travelers=2,
        departure_time="18:30",departure_mode="飞机",region_preferences=["贵阳","凯里"],region_split_confirmed=True)
    req.apply_defaults()
    tool=Mock()
    def search(_,params,**kw):
        name=params["query"]
        return [dict(name="贵州小众汽车科技有限公司",rating=5),
                dict(name="小众轻奢馆",amap_category="购物服务",place_id="bad",location={"lat":26,"lng":107}),
                dict(name=name,address=params["location"]+"测试地址",place_id=name,
                     location={"lat":26,"lng":107},amap_category="风景名胜")]
    tool.call.side_effect=search
    monkeypatch.setattr(research_agent,"get_tool_manager",lambda:tool)
    assert not permitted(req,dict(name="贵阳小众汽车有限公司"))
    agent=research_agent.ResearchOrchestratorAgent.__new__(research_agent.ResearchOrchestratorAgent)
    assert [x.name for x in agent._experience_worker(req,"landmark","甲秀楼",None,limit=1)]==["甲秀楼"]
    trip_id=uuid4().hex
    days=[dict(day_number=i,city="贵阳市" if i<3 else "凯里市",items=[
        dict(time="10:00",activity="attraction",name=n,location=n,duration_minutes=60,reason="test")])
        for i,n in enumerate(["甲秀楼","黔灵山公园","西江千户苗寨","下司古镇"],1)]
    workspace_service.seed(trip_id,days)
    graph=get_compiled_graph()
    cfg=_config_for(trip_id)
    graph.update_state(cfg,dict(session_id=trip_id,stage="done",travel_requirement=req.model_dump(),
        conversation_history=[dict(role="user",content="旧规划")],itinerary={"days":days}),as_node="final_output")
    def send(msg):
        list(_stream_turn(trip_id,msg,"u"))
        return graph.get_state(cfg).values
    first=send("我只想去凯里1天，而且只去凯德苗寨，不去千户苗寨")
    assert "请确认" in first["pending_response"]
    assert workspace_service.get(trip_id).plan_version==1
    result=send("郎德苗寨景区")
    saved=workspace_service.get(trip_id)
    assert saved.plan_version==2 and len(saved.days)==4, result["pending_response"]
    assert [d.city for d in saved.days]==["贵阳市","贵阳市","凯里市","贵阳市"]
    assert [x.name for x in saved.days[2].items if x.activity=="attraction"]==["郎德苗寨景区"]
    assert "千户苗寨" not in str(saved.days)
    assert result["edit_history_start"]==1
    assert len(result["conversation_history"][1:])==4

    # Restore the original two-day allocation and issue the complete request in one turn.
    workspace_service.seed(trip_id,days,version=3)
    result=send("第3天去凯里，不想去千户苗寨，想去朗德苗寨。凯里只去一天，第4天重新安排")
    saved=workspace_service.get(trip_id)
    assert saved.plan_version==4
    assert [d.city for d in saved.days]==["贵阳市","贵阳市","凯里市","贵阳市"]
    assert [i.name for i in saved.days[2].items if i.activity=="attraction"]==["郎德苗寨景区"]
    assert any(i.activity=="attraction" for i in saved.days[3].items)
    assert "千户苗寨" not in str(saved.days)
    assert "第4天" in result["pending_response"]
    assert "其他天保持不变" not in result["pending_response"]
    assert [x["day"] for x in result["latest_diff"]["changed_items"]]==[3,4]
    assert result["latest_diff"]["plan_version"]==4
    workspace_service.seed(trip_id,days,version=5)
    result=send("第三天去凯里，第四天回贵阳")
    saved=workspace_service.get(trip_id)
    assert saved.plan_version==6, result["pending_response"]
    assert saved.days[3].city=="贵阳市" and saved.days[3].items
    assert saved.days[0].items[0].name=="甲秀楼"
    result=send("D3去贵阳，D9回凯里")
    assert workspace_service.get(trip_id).plan_version==6
    assert not result.get("latest_diff")
    workspace_service.seed(trip_id,days,version=7)
    result=send("第三天去凯里，只去朗德苗寨")
    assert "凯里有多天安排" in result["pending_response"]
    result=send("是的")
    assert workspace_service.get(trip_id).plan_version==8, result["pending_response"]
    locked=workspace_service.get(trip_id).days
    next(i for i in locked[3].items if i.activity=="attraction").user_locked=True
    workspace_service.seed(trip_id,locked,version=9)
    result=send("第3天去贵阳，第4天去凯里")
    assert workspace_service.get(trip_id).plan_version==9
    assert "锁定" in result["pending_response"]
    workspace_service.seed(trip_id,days,version=10)
    result=send("把第1天和第2天的行程对调")
    saved=workspace_service.get(trip_id)
    assert saved.plan_version==11,result["pending_response"]
    assert [i.name for i in saved.days[0].items if i.activity=="attraction"]==["黔灵山公园"]
