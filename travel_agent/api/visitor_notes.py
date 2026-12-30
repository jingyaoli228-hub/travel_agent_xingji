"""Read the latest published experiences independently of the POI photo cache."""
import json
import re


def visitor_notes(details, collection=None):
    name = str(details.get("name") or "").strip()
    address = str(details.get("address") or "")
    key = re.sub(r"(风景名胜区|风景区|旅游景区|景区)$", "", name)
    if len(key) < 2 or not address:
        return []
    if collection is None:
        from travel_agent.rag.ingestion.embedding_writer import get_collection, load_rag_config
        collection = get_collection(load_rag_config().collections.travel_guides)
    rows = collection.get(where={"canonical_region": {"$in": sorted({key, name})}},
                          include=["metadatas", "documents"], limit=200)
    options = []
    for uid, meta, doc in zip(rows["ids"], rows["metadatas"], rows["documents"]):
        if not re.fullmatch(r"hot200-[0-9a-f]{24}", uid):
            continue
        city = meta.get("destination_city")
        if not city or city not in address:
            continue
        url = "https://www.xiaohongshu.com/explore/" + uid[7:]
        if json.loads(meta.get("_chunk_json") or "{}").get("source_url") != url:
            continue
        tip = doc.partition("游客个人记录（仅供参考）")[2].split("。实际路况")[0].strip()
        match = re.search(r"索道|缆车|排队|预约|步行|徒步|上山|下山|入口|路线|大巴|换乘|拍照|日出|日落|景色|风景|夜景|建筑|古迹|吊脚楼|表演|人多|拥挤|体验|值得|推荐|防滑|车站|打车", tip)
        if not match or len(tip) > 100 or re.search(r"私信|联系|扫码|推广|加群|\d{7}|https?://|^[]）)、，]|[Pp图]\d|没必要带|翻越|逃票|野路|绝对安全", tip):
            continue
        if tip.count("（") != tip.count("）") or tip.count("(") != tip.count(")"):
            continue
        options.append(dict(text=tip, url=url, topic=match[0], date=meta.get("collected_time") or ""))
    notes = []
    for item in sorted(options, key=lambda x: (x["date"], len(x["text"])), reverse=True):
        if all(n["text"] != item["text"] and n["topic"] != item["topic"] for n in notes):
            notes.append(item)
        if len(notes) == 4:
            break
    return notes
