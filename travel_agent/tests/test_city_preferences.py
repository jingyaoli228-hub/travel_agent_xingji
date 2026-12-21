from unittest.mock import Mock
from travel_agent.place_policy import city_pair, permitted
from travel_agent.agents import research_agent
from travel_agent.schemas.travel_requirement import TravelRequirement
from travel_agent.graph.nodes import result_aggregation_node


def test_pair():
    assert city_pair("去贵阳凯里") == ["贵阳", "凯里"]
    assert city_pair("凯里市、贵阳市") == ["凯里", "贵阳"]
    assert not city_pair("贵阳凯里路")


def test_kaili(monkeypatch):
    req = TravelRequirement(destination="贵州", region_preferences=["贵阳", "凯里"], excluded_places=["博物馆"])
    tool = Mock()
    tool.call.return_value = [
        dict(name="凯里路", address="贵州省贵阳市凯里路"),
        dict(name="民族博物馆", address="贵州省黔东南州凯里市"),
        dict(name="下司古镇", address="贵州省黔东南州凯里市", place_id="poi1"),
    ]
    monkeypatch.setattr(research_agent, "get_tool_manager", lambda: tool)
    agent = research_agent.ResearchOrchestratorAgent.__new__(research_agent.ResearchOrchestratorAgent)
    rows = agent._experience_worker(req, "landmark", "贵州 凯里 景点", None, region="凯里")
    assert tool.call.call_args.args[1]["location"] == "凯里市"
    assert [e.name for e in rows] == ["下司古镇"]
    assert not permitted(req, {"name": "故宫博物院"})
    assert not permitted(req, {"name": "展馆", "category": "museum"})


def test_no_change(monkeypatch):
    from travel_agent.api.workspace import workspace_service
    save = Mock()
    monkeypatch.setattr(workspace_service, "apply_chat_plan", save)
    reply = result_aggregation_node({"aggregated_result": {"updated_itinerary": {"days": []}}})
    assert "没有变化" in reply["pending_response"]
    save.assert_not_called()


def test_confirmation_keeps_cities_and_exclusions(no_llm):
    from travel_agent.graph.nodes import user_confirmation_node
    state = {"session_id":"pair-test", "travel_requirement": {
        "destination":"贵州", "duration_days":3, "num_travelers":2,
        "region_preferences":["贵阳","凯里"], "region_split_confirmed":True,
        "requested_places":["凯里路"]},
        "user_message":"请更新本次需求：目的地：贵阳、凯里；天数：3天；人数：2人；兴趣：人文；必去：无；不想去：博物馆。"}
    result = user_confirmation_node(state)["travel_requirement"]
    assert result["region_preferences"] == ["贵阳","凯里"]
    assert result["requested_places"] == []
    assert result["excluded_places"] == ["博物馆"]
