import json
from travel_agent.api.visitor_notes import visitor_notes


def test_notes_are_local_sourced_and_latest_first():
    class Store:
        def get(self, where, **kwargs):
            assert "梵净山" in where["canonical_region"]["$in"]
            ids = ["hot200-" + str(i)*24 for i in range(4)]
            meta = [dict(destination_city="铜仁", collected_time=str(i),
                         _chunk_json=json.dumps(dict(source_url="https://www.xiaohongshu.com/explore/"+uid[7:])))
                    for i, uid in enumerate(ids)]
            return dict(ids=ids, metadatas=meta, documents=["游客个人记录（仅供参考）"+x
                        for x in ["索道上山", "步行至金顶", "索道下山", "私信预约"]])
    assert visitor_notes(dict(name="梵净山", address="黄山市"), Store()) == []
    notes = visitor_notes(dict(name="梵净山风景区", address="铜仁市"), Store())
    assert [n["text"] for n in notes] == ["索道下山","步行至金顶"]
