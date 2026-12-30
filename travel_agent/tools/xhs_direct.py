"""Planning-time Xiaohongshu browser bridge and per-trip handoff.

The browser runs on the Tencent host with a headed Chrome/Xvfb display.  Its
HTTP listener binds only to the Docker bridge and requires a shared secret.
Only session state and public search result metadata enter Redis; SMS codes
are sent directly to the browser service and are never stored here.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import httpx

from travel_agent.config.settings import get_settings

_PREFIX = "travel-agent:xhs-direct:"
_TTL = 3600
_lock = threading.Lock()
_local: dict[str, dict[str, Any]] = {}


def _relevant(result: dict[str, Any], query: str) -> dict[str, Any]:
    if result.get("state") != "done":
        return result
    city = query.split()[0].removesuffix("市")
    travel_words = ("攻略", "旅行", "旅游", "游玩", "怎么玩", "几天", "两天", "三天", "一日游", "路线", "行程", "景点", "打卡", "自由行", "小众", "周末", "古镇", "苗寨", "公园", "徒步", "美食", "一日", "citywalk", "博物馆", "美术馆", "好去处", "宝藏")
    irrelevant = ("摄影师", "婚纱", "约拍", "写真", "避雷摄影", "招募", "招聘", "代拍")
    notes = []
    for note in result.get("notes") or []:
        title = str(note.get("title") or "")
        if city in title and any(word in title.lower() for word in travel_words) and not any(word in title for word in irrelevant):
            if note.get("url") and not any(n["url"] == note["url"] for n in notes):
                notes.append(note)
    return {**result, "state": "done" if notes else "empty", "notes": notes, "query": query}


def enabled() -> bool:
    return bool(os.getenv("XHS_BROWSER_URL") and os.getenv("XHS_BROWSER_TOKEN"))


def _browser(action: str, query: str, **fields: str) -> dict[str, Any]:
    if not enabled():
        return {"state": "unavailable"}
    try:
        with httpx.Client(timeout=60, trust_env=False) as client:
            response = client.post(
                os.environ["XHS_BROWSER_URL"].rstrip("/") + "/" + action,
                headers={"Authorization": "Bearer " + os.environ["XHS_BROWSER_TOKEN"]},
                json={"query": query, **fields},
            )
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError, KeyError):
        return {"state": "unavailable"}


def _redis():
    url = get_settings().redis_url
    if not url:
        return None
    from redis import Redis

    return Redis.from_url(url)


def _key(session_id: str) -> str:
    return _PREFIX + session_id


def save(session_id: str, value: dict[str, Any]) -> None:
    redis = _redis()
    if redis:
        redis.set(_key(session_id), json.dumps(value, ensure_ascii=False), ex=_TTL)
    else:
        with _lock:
            _local[session_id] = value


def load(session_id: str) -> dict[str, Any] | None:
    redis = _redis()
    if redis:
        raw = redis.get(_key(session_id))
        return json.loads(raw) if raw else None
    with _lock:
        return _local.get(session_id)


def status(session_id: str, query: str) -> dict[str, Any]:
    existing = load(session_id)
    if existing and existing.get("state") == "skipped":
        return existing
    if existing and existing.get("state") == "done" and existing.get("query") == query:
        return existing
    result = _browser("status", query)
    if result.get("state") in {"login_blocked", "ip_restricted", "unavailable"}:
        save(session_id, result)
    return result


def start(session_id: str, query: str, phone: str) -> dict[str, Any]:
    result = _relevant(_browser("start", query, phone=phone), query)
    if result.get("state") in {"done", "empty", "needs_code", "login_blocked", "ip_restricted", "unavailable", "send_failed", "send_unconfirmed", "challenge"}:
        save(session_id, result)
    return result


def verify(session_id: str, query: str, code: str) -> dict[str, Any]:
    result = _relevant(_browser("verify", query, code=code), query)
    if result.get("state") == "authenticated":
        return search(session_id, query)
    if result.get("state") in {"done", "empty", "login_blocked", "ip_restricted", "unavailable", "challenge"}:
        save(session_id, result)
    return result


def search(session_id: str, query: str) -> dict[str, Any]:
    result = _relevant(_browser("search", query), query)
    if result.get("state") in {"done", "empty", "challenge", "login_blocked", "ip_restricted", "unavailable"}:
        save(session_id, result)
    return result


def skip(session_id: str) -> dict[str, str]:
    result = {"state": "skipped"}
    save(session_id, result)
    return result


def wait_for_trip(session_id: str, query: str, timeout_seconds: float = 45) -> dict[str, Any]:
    """Give the half sheet time for one action/OTP while other workers run."""
    if not enabled():
        return {"state": "unavailable"}
    current = load(session_id)
    if current and current.get("state") in {"skipped", "unavailable", "login_blocked", "ip_restricted", "challenge"}:
        return current
    if current and current.get("state") in {"done", "empty"} and current.get("query") == query:
        return current
    browser_state = _browser("status", query)
    if browser_state.get("state") == "authenticated":
        result = _relevant(_browser("search", query), query)
        save(session_id, result)
        return result
    if browser_state.get("state") != "needs_login":
        return browser_state
    deadline = time.monotonic() + timeout_seconds
    code_deadline_set = False
    while time.monotonic() < deadline:
        current = load(session_id)
        if current and current.get("state") in {"done", "empty"} and current.get("query") == query:
            return current
        if current and current.get("state") in {"skipped", "unavailable", "login_blocked", "ip_restricted", "challenge", "send_failed", "send_unconfirmed"}:
            return current
        if current and current.get("state") == "needs_code" and not code_deadline_set:
            deadline = max(deadline, time.monotonic() + 105)
            code_deadline_set = True
        time.sleep(1)
    return {"state": "timeout"}
