"""Explicit destination and category constraints shared by search and planning."""
import re


def city_pair(text):
    text = re.sub(r"(贵阳|凯里)市区", r"\1", text or "")
    match = re.search(r"(贵阳|凯里)市?[\s、，,和及到与/]*(贵阳|凯里)市?(?!路|街|巷|大道)", text or "")
    if match and match[1] != match[2] and not re.search(r"不去|不要|排除|改成|换成", text):
        return list(match.groups())
    return []


def city_scope(region):
    return {"贵阳": "贵阳市", "凯里": "凯里市"}.get((region or "").removesuffix("市区").removesuffix("市"))


LANDMARKS = {
    "贵阳市": ["黔灵山公园", "甲秀楼", "青云市集"],
    "凯里市": ["西江千户苗寨", "下司古镇", "凯里市苗侗风情园"],
}


def landmark_rank(name):
    return next((names.index(name) for names in LANDMARKS.values() if name in names), 10)


def permitted(req, item):
    name = item.get("name") or ""
    if item.get("type") != "food" and re.search(r"咖啡|coffee|caf[eé]", name, re.I):
        if not any(x and x in name for x in req.requested_places):
            return False
    if "博物馆" in req.excluded_places and re.search(
        "博物馆|博物院|museum", " ".join(str(item.get(k) or "") for k in ("name", "category", "type", "types")), re.I
    ):
        return False
    if any(city_scope(r) for r in req.region_preferences) and re.fullmatch(r"(贵阳|凯里)(路|街|巷|大道)(?:口|站|公交站)?", name):
        return False
    return not any(term and term != "无" and term in name for term in req.excluded_places)
