"""Default public web guide search, with Baidu then Sogou fallback.

Only public result snippets are used. No Google service or account is needed.
"""

from __future__ import annotations

from html.parser import HTMLParser
from html import unescape
from urllib.parse import urljoin, urlsplit, urlunsplit
import json
import re

import requests


class IndexUnavailable(requests.RequestException):
    """The provider cannot currently serve indexed results."""


def _exa_search(query: str, limit: int) -> list[dict]:
    response = requests.post(
        "https://mcp.exa.ai/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "web_search_exa", "arguments": {"query": query, "numResults": limit}}},
        headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
        timeout=18,
    )
    response.raise_for_status()
    body = response.content.decode("utf-8", "replace")
    # Exa returns one SSE event whose JSON contains several result sections.
    # splitlines() loses the payload when snippets contain literal newlines.
    payload = json.loads(body.split("data: ", 1)[1] if "data: " in body else body)
    result = payload.get("result") or {}
    if payload.get("error") or result.get("isError") or (result.get("_meta") or {}).get("ai.exa/rateLimited"):
        raise IndexUnavailable("公开搜索服务受限")
    rows = []
    for block in (payload.get("result") or {}).get("content", []):
        content = block.get("text", "")
        for match in re.finditer(r"(?:^|\n)Title: (.*?)\nURL: (.*?)(?=\n)", content, re.S):
            title, url = match.group(1).strip(), unescape(match.group(2).strip())
            if title and url.startswith("https://"):
                next_title = content.find("\nTitle: ", match.end())
                snippet = content[match.end():next_title if next_title >= 0 else None][:2500]
                rows.append({"title": title, "url": url, "snippet": snippet, "platform": "web"})
    return rows[:limit]


def discovery_terms(keywords):
    labels = {"local_life": "本地生活", "culture": "历史文化", "nature": "自然风光",
              "architecture": "历史建筑", "food": "美食", "photography": "摄影", "niche": "小众",
              "landmark": "地标", "shopping": "逛街", "nightlife": "夜游"}
    terms = [labels.get(k, k) for k in keywords or [] if k]
    return " ".join(dict.fromkeys(terms))[:36]


def social_query(city, preferences):
    focus = discovery_terms(preferences)
    return f"{city} {focus} 旅游景点 游玩攻略" if focus else f"{city} 旅游攻略 行程路线"


def search_indexed_xhs(destination: str, keywords: list[str] | None = None, limit: int = 5) -> list[dict]:
    """Search public indexes for real Xiaohongshu note URLs.

    This does not claim to be the signed-in Xiaohongshu search endpoint. It
    remains useful when the cloud egress is blocked before login (300012).
    """
    city = destination.strip()
    if not city:
        return []
    queries = [f"site:xiaohongshu.com {city} {discovery_terms(keywords)} 旅行攻略 景点",
               f"site:xiaohongshu.com {city} citywalk 路线 游玩"]
    found: dict[str, dict] = {}
    failures = 0
    for query in queries:
        try:
            rows = _exa_search(query, 12)
        except IndexUnavailable:
            if not found:
                raise
            break
        except (requests.RequestException, ValueError, KeyError):
            failures += 1
            if failures == len(queries):
                raise IndexUnavailable("公开搜索服务暂不可用")
            continue
        for row in rows:
            parsed = urlsplit(row["url"])
            if parsed.hostname not in {"www.xiaohongshu.com", "xiaohongshu.com"}:
                continue
            if not re.match(r"^/(?:explore|discovery/item|search_result)/[a-f0-9]{16,32}$", parsed.path):
                continue
            evidence = f"{row['title']} {row['snippet']}"
            if city not in evidence:
                continue
            if not re.search(r"旅游|攻略|路线|景点|徒步|citywalk|打卡|一日游|两日游|小众|周末|苗寨|古镇|花海|故宫|胡同|西湖|园林|逛|游玩", row["title"], re.I):
                continue
            if re.search(r"酒店|民宿|住宿|公寓|房价|售楼|摄影师|婚纱|约拍|写真|代拍|招聘", row["title"]):
                continue
            clean_url = urlunsplit(("https", "www.xiaohongshu.com", parsed.path, "", ""))
            score = (3 if city in row["title"] else 1) + sum(word in evidence for word in ("路线", "攻略", "景点", "citywalk", "游玩"))
            found[clean_url] = {**row, "url": clean_url, "platform": "xiaohongshu_indexed", "score": score}
        if len(found) >= limit:
            break
    return sorted(found.values(), key=lambda item: item["score"], reverse=True)[:limit]


class _Results(HTMLParser):
    def __init__(self, host: str) -> None:
        super().__init__()
        self.host = host
        self.rows: list[dict] = []
        self._heading = False
        self._anchor = False
        self._title: list[str] = []
        self._url = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "h3":
            self._heading = True
        if tag == "a" and self._heading and values.get("href"):
            self._anchor = True
            self._url = urljoin(self.host, values["href"] or "")
            self._title = []

    def handle_data(self, data: str) -> None:
        if self._anchor:
            self._title.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._anchor:
            title = "".join(self._title).strip()
            if title and self._url.startswith("https://"):
                self.rows.append({"title": title, "url": self._url, "snippet": title, "platform": "web"})
            self._anchor = False
        if tag == "h3":
            self._heading = False


def search_public_guides(destination: str, keywords: list[str] | None = None, limit: int = 5) -> list[dict]:
    query = f"{destination} {discovery_terms(keywords)}旅游景点 旅游攻略"
    headers = {"User-Agent": "Mozilla/5.0 (Xingji travel research)"}
    engines = (
        ("https://www.baidu.com/s", "wd", "utf-8"),
        ("https://www.sogou.com/web", "query", "utf-8"),
        ("https://cn.bing.com/search", "q", "utf-8"),
    )
    errors: list[str] = []
    for url, param, encoding in engines:
        try:
            response = requests.get(url, params={param: query}, headers=headers, timeout=12)
            response.raise_for_status()
            if "captcha" in response.url or "wappass" in response.url:
                errors.append(f"{url}: captcha")
                continue
            parser = _Results(url)
            parser.feed(response.content.decode(encoding, "replace"))
            rows = list({row["url"]: row for row in parser.rows}.values())
            if rows and ("baidu.com" in url or any(len(row["snippet"]) > len(row["title"]) + 10 for row in rows)):
                return rows[:limit]
            errors.append(f"{url}: no results")
        except (requests.RequestException, ValueError) as exc:
            errors.append(f"{url}: {type(exc).__name__}")
    # Public Exa MCP endpoint needs no local CLI; usable from the cloud worker.
    try:
        rows = _exa_search(query, limit)
        if rows:
            return rows[:limit]
        errors.append("Exa: no results")
    except (requests.RequestException, ValueError, KeyError) as exc:
        errors.append(f"Exa: {type(exc).__name__}")
    return [{"success": False, "error": "; ".join(errors)}]
