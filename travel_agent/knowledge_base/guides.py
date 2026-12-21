"""Incremental Beijing/Hangzhou guide slices for search-time retrieval."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import requests

from travel_agent.tools.web_guides import search_public_guides

CITIES = ("北京", "杭州")
KINDS = ("order_pair", "poi_play", "niche_poi", "pitfall")
ARROW = re.compile(r"\s*(?:→|➜|->|—>|＞)\s*")
DURATION = re.compile(r"([\u4e00-\u9fa5]{2,12}?)(?:建议游玩|游玩|逛|耗时|需)[^。\n]{0,8}?(\d+(?:\.\d+)?)\s*(小时|分钟)")
NICHE = re.compile(r"(?:小众|冷门|私藏|人少)[^。\n]{0,30}?([\u4e00-\u9fa5]{2,12}(?:公园|街区|书店|博物馆|美术馆|村|巷|园))")
FOCUSED_POIS = {"北京": ("故宫", "颐和园"), "杭州": ("西湖", "灵隐寺")}
HOUR_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[-~～至到]\s*(\d+(?:\.\d+)?))?\s*小时")
MINUTE_RANGE = re.compile(r"(\d{2,3})\s*分钟")


def db_path() -> Path:
    return Path(os.environ.get("GUIDE_KB_PATH", "runtime/guide_kb.sqlite3"))


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = path or db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(target)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS guide_slices (
        id INTEGER PRIMARY KEY, city TEXT NOT NULL, kind TEXT NOT NULL,
        key TEXT NOT NULL, value TEXT NOT NULL, source_url TEXT NOT NULL,
        source_title TEXT NOT NULL, source_type TEXT NOT NULL, fetched_at TEXT NOT NULL,
        UNIQUE(city, kind, key, source_url)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_guide_city_kind_time ON guide_slices(city, kind, fetched_at DESC)")
    return db


def extract_slices(city: str, title: str, url: str, content: str, source_type: str = "web") -> list[dict[str, str]]:
    if not url.startswith("https://"):
        return []
    rows: list[dict[str, str]] = []
    for sentence in re.split(r"[。；;：:\n]", content):
        if "→" not in sentence and "->" not in sentence and "➜" not in sentence:
            continue
        parts = [re.sub(r"^(?:先去|先到|从|路线为|前往)", "", part.strip()) for part in ARROW.split(sentence)]
        for before, after in zip(parts, parts[1:]):
            before = re.search(r"[\u4e00-\u9fa5]{2,12}$", before)
            after = re.match(r"[\u4e00-\u9fa5]{2,12}", after)
            if before and after and before.group() != after.group():
                a, b = before.group(), after.group()
                rows.append({"city": city, "kind": "order_pair", "key": f"{a}|{b}", "value": f"{a}→{b}", "source_url": url, "source_title": title, "source_type": source_type})
    for name, amount, unit in DURATION.findall(content):
        minutes = int(float(amount) * (60 if unit == "小时" else 1))
        if 15 <= minutes <= 720:
            rows.append({"city": city, "kind": "poi_play", "key": name, "value": str(minutes), "source_url": url, "source_title": title, "source_type": source_type})
    for name in NICHE.findall(content):
        rows.append({"city": city, "kind": "niche_poi", "key": name, "value": name, "source_url": url, "source_title": title, "source_type": source_type})
    for line in content.splitlines():
        if any(word in line for word in ("避坑", "注意", "排队", "预约")) and 8 <= len(line) <= 180:
            rows.append({"city": city, "kind": "pitfall", "key": line[:40], "value": line[:180], "source_url": url, "source_title": title, "source_type": source_type})
    return rows


def extract_focused_duration(city: str, poi: str, title: str, url: str, snippet: str) -> dict[str, str] | None:
    """Accept a duration only when a page specifically names the POI and time."""
    if poi not in title or not url.startswith("https://"):
        return None
    relevant = re.search(r"(?:建议游玩时长|建议游玩时间|游览时长|游玩时长|游玩时间|游玩路线|游览路线|逛完)[^。\n]{0,60}", snippet)
    text = relevant.group() if relevant else title
    match = HOUR_RANGE.search(text)
    if match:
        start = float(match.group(1))
        end = float(match.group(2) or start)
        minutes = round((start + end) * 30)
    else:
        match = MINUTE_RANGE.search(text)
        minutes = int(match.group(1)) if match else 0
    if not 15 <= minutes <= 720:
        return None
    return {"city": city, "kind": "poi_play", "key": poi, "value": str(minutes),
            "source_url": url, "source_title": title, "source_type": "web"}


def upsert(db: sqlite3.Connection, rows: list[dict[str, str]], now: datetime | None = None) -> int:
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    count = 0
    for row in rows:
        if row["kind"] not in KINDS or row["city"] not in (*CITIES, "贵阳"):
            continue
        db.execute("""INSERT INTO guide_slices(city,kind,key,value,source_url,source_title,source_type,fetched_at)
            VALUES(:city,:kind,:key,:value,:source_url,:source_title,:source_type,:fetched_at)
            ON CONFLICT(city,kind,key,source_url) DO UPDATE SET
            value=excluded.value, source_title=excluded.source_title,
            source_type=excluded.source_type, fetched_at=excluded.fetched_at""", {**row, "fetched_at": stamp})
        count += 1
    db.commit()
    return count


def recent(db: sqlite3.Connection, city: str, kind: str, days: int = 7) -> list[dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return [dict(row) for row in db.execute(
        "SELECT * FROM guide_slices WHERE city=? AND kind=? AND fetched_at>=? ORDER BY fetched_at DESC LIMIT 100",
        (city, kind, cutoff),
    )]


def weekly_dedupe(db: sqlite3.Connection) -> int:
    """Keep the newest evidence per semantic slice and source host."""
    keep: set[tuple[str, str, str, str]] = set()
    remove: list[int] = []
    for row in db.execute("SELECT id,city,kind,key,source_url FROM guide_slices ORDER BY fetched_at DESC, id DESC"):
        identity = (row["city"], row["kind"], row["key"], urlparse(row["source_url"]).hostname or "")
        if identity in keep:
            remove.append(row["id"])
        else:
            keep.add(identity)
    db.executemany("DELETE FROM guide_slices WHERE id=?", [(item,) for item in remove])
    db.commit()
    return len(remove)


def crawl_city(city: str, db: sqlite3.Connection) -> int:
    count = 0
    for focus in ("游览顺序 时长 避坑", "小众景点 私藏街区"):
        sources = search_public_guides(city, [focus], limit=4)
        for source in sources:
            if source.get("success") is False:
                continue
            text = f"{source.get('title', '')}\n{source.get('snippet', '')}"
            url = source.get("url", "")
            if url.startswith("https://") and "sogou.com/link" not in url:
                try:
                    page = requests.get(f"https://r.jina.ai/{url}", timeout=10)
                    if page.ok and len(page.content) < 500_000:
                        text += "\n" + page.content.decode("utf-8", "replace")[:20_000]
                except requests.RequestException:
                    pass
            count += upsert(db, extract_slices(city, source.get("title", ""), url, text))
    for poi in FOCUSED_POIS[city]:
        duration_rows = []
        for source in search_public_guides(city, [f"{poi} 建议游玩时长"], limit=5):
            if source.get("success") is False:
                continue
            row = extract_focused_duration(city, poi, source.get("title", ""), source.get("url", ""), source.get("snippet", ""))
            if row:
                host = urlparse(row["source_url"]).hostname or ""
                score = (3 if any(site in host for site in ("qunar.com", "trip.com", "ctrip.com")) else 0)
                score += 2 if re.search(r"\d+(?:[-~～至到]\d+)?小时(?:游玩|游览|逛)", row["source_title"]) else 0
                score -= 2 if "dailugou.com" in host else 0
                duration_rows.append((score, row))
        if duration_rows:
            count += upsert(db, [max(duration_rows, key=lambda item: item[0])[1]])
    return count


def crawl_daily(path: Path | None = None) -> dict[str, int]:
    with connect(path) as db:
        counts = {city: crawl_city(city, db) for city in CITIES}
        if datetime.now(timezone.utc).weekday() == 0:
            weekly_dedupe(db)
        return counts


def merge_evidence(city: str, live_sources: list[Any], path: Path | None = None) -> dict[str, Any]:
    """Live evidence wins on identical order pairs and POIs; KB ages out at 7d."""
    live_rows = []
    for source in live_sources:
        url = getattr(source, "url", "")
        live_rows.extend(extract_slices(city, getattr(source, "title", ""), url, getattr(source, "snippet", "") or "", "live"))
    with connect(path) as db:
        kb_rows = {kind: recent(db, city, kind) for kind in KINDS}
    merged: dict[str, list[dict[str, Any]]] = {}
    for kind in KINDS:
        by_key = {}
        for row in kb_rows[kind]:
            by_key.setdefault(row["key"], row)
        by_key.update({row["key"]: row for row in live_rows if row["kind"] == kind})
        merged[kind] = list(by_key.values())
    return {
        "soft_order_evidence": [{"before": row["key"].split("|")[0], "after": row["key"].split("|")[1],
                                 "url": row["source_url"], "source": row["source_type"]}
                                for row in merged["order_pair"]],
        "soft_order_available": bool(merged["order_pair"]),
        "play_meta": [{"name": row["key"], "duration_minutes": int(row["value"]),
                       "duration_source": row["source_type"], "url": row["source_url"]}
                      for row in merged["poi_play"]],
        "niche_pois": [{"name": row["value"], "url": row["source_url"]} for row in merged["niche_poi"]],
        "pitfalls": [{"text": row["value"], "url": row["source_url"]} for row in merged["pitfall"]],
    }
