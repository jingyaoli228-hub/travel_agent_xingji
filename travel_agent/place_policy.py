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


_BUSINESS = re.compile(r"有限公司|有限责任|汽车(?:科技|销售|维修|服务|租赁|美容)|汽修|修理厂|车行|经销商|4S店|办事处|营业厅|售楼处|写字楼|办公楼|物流园|快递站|小卖部|便利店|停车场|售票处|加油站|充电站|公交站", re.I)
_VISIT = re.compile(r"景区|景点|风景|公园|古镇|古城|古村|古街|遗址|故居|纪念馆|博物|美术馆|展览馆|艺术|文创|文化街|历史街|步行街|老街|夜市|市集|苗寨|侗寨|寺庙|教堂|剧院|动物园|植物园|游乐|海洋馆|广场|瀑布|湿地|观景|温泉|沙滩|峡谷|栈道|山$|湖$|寺$|塔$|巷$|楼$")


def visit_score(item, tag):
    name = item.get("name") or ""
    category = item.get("amap_category", "")
    if not name or _BUSINESS.search(name) or re.search("公司企业|汽车服务|汽车销售|汽车维修|金融保险|商务住宅|医疗保健", category):
        return -1
    if tag == "food":
        return 1
    if str(item.get("place_id") or "").startswith(("photon:", "osm:")):
        if re.search("公路|住宅|小区|写字楼|大厦|产业园|工业园", name):
            return -1
        if not (_VISIT.search(name) or re.search(r"\b(park|museum|palace|temple|garden|castle|cathedral|gallery|beach|monument|shrine|theatre|plaza)\b",name,re.I)):
            return -1
    if "amap_category" in item and (not item.get("place_id") or not item.get("location")):
        return -1
    if re.search("风景名胜|公园广场|博物馆|美术馆|旅游景点", category):
        return 3
    if re.search("购物服务|餐饮服务|生活服务|住宿服务",category) and tag != "shopping":
        return -1
    if _VISIT.search(name) or (tag == "shopping" and re.search("购物中心|商场", category)):
        return 2
    if "amap_category" in item:
        return -1
    return 1


def permitted(req, item):
    name = item.get("name") or ""
    if _BUSINESS.search(name):
        return False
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
