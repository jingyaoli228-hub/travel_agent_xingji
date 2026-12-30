from travel_agent.agents.research_agent import map_term, concrete_name, guide_names
from travel_agent.tools import xhs_direct
from travel_agent.tools.amap_places import dining_fields
from travel_agent.tools.web_guides import social_query


def test_source_queries():
    for term in ("贵阳 小众", "贵阳历史文化", "贵阳景点", "贵阳小众汽车有限公司"):
        assert not map_term(term, "贵阳")
        assert not concrete_name(term, "贵阳")
    assert map_term("贵阳 博物馆 历史文化", "贵阳") == "博物馆"
    assert map_term("贵阳美术馆", "贵阳") == "美术馆"
    assert social_query("贵阳", ["小众"]) == "贵阳 小众 旅游景点 游玩攻略"
    assert guide_names(dict(niche_pois=[dict(name="贵阳小众汽车有限公司")], play_meta=[],
                            soft_order_evidence=[dict(before="甲秀楼", after="青云市集")])) == ["甲秀楼", "青云市集"]


def test_dining():
    info = dining_fields({"business": {"tag": "丝娃娃,特色菜,丝娃娃,酸汤鱼", "keytag": "贵州菜"},
                          "photos": [{"url": "http://example.org/a"}]})
    assert info["dish_tags"] == "丝娃娃 · 酸汤鱼"
    assert info["photos"] == ["https://example.org/a"]
    assert not dining_fields({})["dish_tags"]


def test_verified_then_search(monkeypatch):
    calls = []
    def browser(action, query, **kwargs):
        calls.append(action)
        if action == "verify":
            return {"state": "authenticated"}
        assert not kwargs
        return {"state": "done", "notes": [{"title": t, "url": t} for t in
            ["贵阳周末", "贵阳周末", "贵阳约拍攻略", "杭州攻略"]]}
    monkeypatch.setattr(xhs_direct, "_browser", browser)
    monkeypatch.setattr(xhs_direct, "save", lambda *_: None)
    result = xhs_direct.verify("session", "贵阳 小众", "000000")
    assert calls == ["verify", "search"]
    assert len(result["notes"]) == 1


def test_index_quota_is_not_empty_results(monkeypatch):
    import pytest
    from travel_agent.tools import web_guides
    class Response:
        content = b'{"result":{"_meta":{"ai.exa/rateLimited":true}}}'

        def raise_for_status(self):
            pass

    monkeypatch.setattr(web_guides.requests, "post", lambda *args, **kwargs: Response())
    with pytest.raises(web_guides.IndexUnavailable):
        web_guides.search_indexed_xhs("贵阳")
