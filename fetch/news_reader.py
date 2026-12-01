"""企业新闻稿的通用读法（M64）。

一家公司的新闻栏目网址记在上市药企名单里（Atlas 的 listed_pharma.json 那一行的 news_page，同步到 fetch/sites/listed_companies.json 的 news 段），不为每家写适配程序：
  1. 读列表页：静态页直接读（scrapling 简单请求），空壳页（内容靠脚本）用浏览器读（fetch.web_client.fetch_page）；
  2. 把页面上的链接连同它周围的文字，交给自建模型（OpenAI 兼容接口）认出“哪些是一条新闻”，给出标题和日期；
     链接地址不由模型写，只回编号，地址从页面上取，模型编不出网址；
  3. 逐条读正文（trafilatura 提正文），标题日期对不上页面的记为认错。
有订阅源的（美通社按公司的 RSS）走 read_rss，不用模型。
守规矩：robots 写明禁止的、条款写明禁止的、要登录弹验证被拒的，名单里写 skip 原因，一律不读；读时碰到 403/429/验证页就停这一家。
同一个主机两次请求之间至少隔 PACE 秒。只读不写库：read_company 返回结果，不落盘。
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import httpx
from lxml import html as lxml_html

USER_AGENT = "Mozilla/5.0 (compatible; BioRadarFabric/1.0; research, low-rate)"
MODEL_URL_ENV = "DATAFABRIC_NEWS_MODEL_URL"  # 自建模型的 OpenAI 兼容地址，如 http://172.20.72.25:60000/v1
MODEL_NAME_ENV = "DATAFABRIC_NEWS_MODEL_NAME"
PACE = 10.0  # 同一主机两次请求的最小间隔（秒）
BATCH = 50  # 一次问模型多少个候选链接
BLOCK_WORDS = ("captcha", "验证码", "滑动验证", "人机验证", "cf-chl", "access denied", "请登录")


class Refused(Exception):
    """被拒、要登录、弹验证、robots 禁止：这一家停下，不绕。"""


def load_pages(path: Path | None = None) -> list[dict]:
    """每家公司的新闻栏目：从上市药企清单（fetch/sites/listed_companies.json，由 ops/sync_listed.py 从 Atlas 名单生成）的 news 段读。
    每项：company、url、mode（static/browser/rss）、detail_mode（可选）、body（store 存正文 / title_only 只记标题日期链接）、skip（不读的原因）。"""
    from fetch import listed
    data = json.loads(path.read_text(encoding="utf-8")) if path else listed.load()
    return (data or {}).get("news", [])


class Pacer:
    """同一主机两次请求之间隔 PACE 秒。"""

    def __init__(self, seconds: float = PACE, sleep=time.sleep, clock=time.monotonic):
        self.seconds, self.sleep, self.clock, self.last = seconds, sleep, clock, {}

    def wait(self, url: str) -> None:
        host = urlparse(url).netloc
        if host in self.last:
            left = self.seconds - (self.clock() - self.last[host])
            if left > 0:
                self.sleep(left)
        self.last[host] = self.clock()


# ---------------------------------------------------------------------------  robots


ROBOTS: dict = {}  # 主机 -> 解析好的 robots（None = 没有 robots，按允许）；一个进程里每个主机只读一次


def robots_ok(url: str, pacer: Pacer, get=None) -> bool:
    """robots.txt 允许我们读这个网址。没有 robots（404）、读不到都按允许；写明禁止才是 False。每个主机只读一次 robots。"""
    parts = urlparse(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    if robots_url not in ROBOTS:
        pacer.wait(robots_url)
        get = get or (lambda u: httpx.get(u, headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True))
        parser = None
        try:
            resp = get(robots_url)
            ctype = (resp.headers.get("content-type") or "").lower()
            if resp.status_code == 200 and "text/plain" in ctype:  # 404，或没有 robots 时回了网页：按允许
                parser = robotparser.RobotFileParser()
                parser.parse(resp.text.splitlines())
        except Exception:
            parser = None
        ROBOTS[robots_url] = parser
    parser = ROBOTS[robots_url]
    return True if parser is None else parser.can_fetch(USER_AGENT, url)


# ---------------------------------------------------------------------------  读页面


def page_html(page) -> str:
    for attr in ("html_content", "body"):
        value = getattr(page, attr, None)
        if value:
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
    return str(page)


def fetch(url: str, mode: str, pacer: Pacer, fetch_page=None) -> str:
    """读一个页面，返回 html。mode: static（简单请求）或 browser（浏览器）。碰到被拒、验证页抛 Refused。"""
    if fetch_page is None:
        from fetch.web_client import fetch_page
    pacer.wait(url)
    try:
        got = fetch_page(url, use_simple_fetch=(mode == "static"))
    except RuntimeError as exc:  # fetch_page 对非 2xx 抛 "HTTP 403，页面请求被拒绝"
        if re.search(r"HTTP (401|403|429)", str(exc)):
            raise Refused(str(exc)) from exc
        raise
    text = page_html(got["page"])
    low = text[:6000].lower()
    if len(text) < 3000 and any(word in low for word in BLOCK_WORDS):
        raise Refused("页面是验证或拒绝页")
    return text


def candidates(html: str, base: str) -> list[dict]:
    """页面上的候选链接：文字、周围的文字、绝对网址。去掉空文字、锚点、脚本、邮件，同一网址只留一个。"""
    tree = lxml_html.fromstring(html)
    seen, out = set(), []
    for anchor in tree.iter("a"):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base, href)
        text = " ".join(anchor.text_content().split())
        node, context = anchor, text
        for _ in range(4):  # 往上找，直到周围的字比链接文字多出一截（日期、摘要），但别太长
            parent = node.getparent()
            if parent is None:
                break
            around = " ".join(parent.text_content().split())
            if len(around) > 300:
                break
            node, context = parent, around
            if len(around) > len(text) + 8:
                break
        if not (text or context) or url in seen:
            continue
        seen.add(url)
        out.append({"i": len(out), "text": text[:120], "context": context[:260], "url": url})
    return out


# ---------------------------------------------------------------------------  自建模型


PROMPT = (
    "下面是一家药企官网新闻栏目列表页上的链接，每条有编号、链接文字、周围的文字。"
    "请挑出其中“一条新闻稿或新闻报道”的链接（不要导航、分页、栏目名、页脚、社交媒体、联系我们、下载、更多），"
    "给出每条新闻的标题和发布日期（YYYY-MM-DD；周围文字里没有日期就写 null，不要猜）。"
    "只输出一个 JSON 数组，每项形如 {\"i\":编号,\"title\":\"标题\",\"date\":\"2026-01-02\"}。没有就输出 []。\n\n"
)


def ask_model(batch: list[dict], post=None) -> list[dict]:
    base = os.environ.get(MODEL_URL_ENV, "").rstrip("/")
    name = os.environ.get(MODEL_NAME_ENV, "")
    lines = [f"[{c['i']}] 文字：{c['text']} | 周围：{c['context']}" for c in batch]
    body = {"model": name, "temperature": 0, "max_tokens": 4000,
            "messages": [{"role": "user", "content": PROMPT + "\n".join(lines)}],
            "chat_template_kwargs": {"enable_thinking": False}}
    post = post or (lambda b: httpx.post(base + "/chat/completions", json=b, timeout=300, trust_env=False).json())
    reply = post(body)["choices"][0]["message"]["content"]
    return parse_items(reply, {c["i"] for c in batch})


def parse_items(reply: str, valid: set[int]) -> list[dict]:
    """模型的回答里取出 JSON 数组；编号不在这一批里的、没有标题的丢掉。"""
    match = re.search(r"\[.*\]", reply, re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    items = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict) or row.get("i") not in valid or not str(row.get("title") or "").strip():
            continue
        date = row.get("date")
        date = date if isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) else None
        items.append({"i": row["i"], "title": str(row["title"]).strip(), "date": date})
    return items


def recognize(cands: list[dict], post=None, want: int | None = None) -> list[dict]:
    """全页候选分批交给模型，返回认出的新闻条目（带网址）。want：试读只要前几条，够了就不再问后面的批次。"""
    by_i = {c["i"]: c for c in cands}
    found, taken = [], set()
    for start in range(0, len(cands), BATCH):
        for item in ask_model(cands[start:start + BATCH], post=post):
            if item["i"] in taken:
                continue
            taken.add(item["i"])
            found.append({**item, "url": by_i[item["i"]]["url"]})
        if want and len(found) >= want:
            break
    return found


# ---------------------------------------------------------------------------  正文和核对


def read_article(html: str, url: str) -> dict:
    import trafilatura
    text = trafilatura.extract(html, url=url, include_comments=False) or ""
    meta = trafilatura.extract_metadata(html)
    tree = lxml_html.fromstring(html)
    titles = [(meta.title if meta and meta.title else "")]
    titles += [" ".join(t.text_content().split()) for t in tree.iter("title")]
    titles += [" ".join(h.text_content().split()) for h in tree.iter("h1", "h2")][:4]
    return {"text": text, "titles": [t for t in titles if t]}


def norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", s or "").lower()


def title_matches(model_title: str, article: dict) -> bool:
    want = norm(model_title)
    if not want:
        return False
    head = norm(article["text"][:800])
    for found in article["titles"]:
        have = norm(found)
        if want in have or (len(have) > 6 and have in want):
            return True
        if difflib.SequenceMatcher(None, want, have).ratio() >= 0.8:
            return True
    return want in head


def date_matches(date: str | None, article: dict, html: str) -> bool | None:
    """模型给的日期在页面上能找到：True；找不到：False；模型没给日期：None。"""
    if not date:
        return None
    y, m, d = (int(x) for x in date.split("-"))
    pat = rf"{y}\s*[-./年]\s*0?{m}\s*[-./月]\s*0?{d}(?!\d)|{y}{m:02d}{d:02d}|\b0?{m}[/-]0?{d}[/-]{y}\b"
    pat += rf"|\b0?{d}\s+\w+\s+{y}\b|\w+\s+0?{d},?\s+{y}\b"
    return re.search(pat, article["text"] + " " + html) is not None


# ---------------------------------------------------------------------------  订阅源


def read_rss(xml: str) -> list[dict]:
    """RSS 里的条目：标题、网址、日期。不用模型。"""
    from xml.etree import ElementTree
    root = ElementTree.fromstring(xml.encode("utf-8") if isinstance(xml, str) else xml)
    out = []
    for item in root.iter("item"):
        out.append({"title": (item.findtext("title") or "").strip(), "url": (item.findtext("link") or "").strip(),
                    "date": (item.findtext("pubDate") or "").strip()})
    return out


# ---------------------------------------------------------------------------  一家公司


def read_company(entry: dict, pacer: Pacer, limit: int = 20, post=None, fetch_page=None, robots_get=None) -> dict:
    """读一家：名单里记了 skip 就不读；robots 禁止不读；返回列表页认出的条数和前 limit 条的核对结果。"""
    result = {"company": entry["company"], "url": entry["url"], "mode": entry["mode"]}
    if entry.get("skip"):
        return {**result, "status": "skipped", "reason": entry["skip"]}
    if not robots_ok(entry["url"], pacer, robots_get):
        return {**result, "status": "skipped", "reason": "robots 禁止"}
    if entry["mode"] == "rss":
        return {**result, **read_feed(entry, pacer, robots_get)}
    try:
        listing = fetch(entry["url"], entry["mode"], pacer, fetch_page)
        cands = candidates(listing, entry["url"])
        items = recognize(cands, post=post, want=limit)
        result.update(candidates=len(cands), recognized=len(items), items=[])
        for item in items[:limit]:
            if entry.get("body") == "title_only":  # 条款不许用、复制正文：只记标题、日期、链接，不读条目页
                result["items"].append(item)
                continue
            if not robots_ok(item["url"], pacer, robots_get):
                result["items"].append({**item, "check": "robots 禁止"})
                continue
            html = fetch(item["url"], entry.get("detail_mode", entry["mode"]), pacer, fetch_page)
            article = read_article(html, item["url"])
            result["items"].append({**item, "title_ok": title_matches(item["title"], article),
                                    "date_ok": date_matches(item["date"], article, html),
                                    "page_titles": article["titles"][:2], "text_len": len(article["text"])})
        result["status"] = "read"
    except Refused as exc:
        result.update(status="refused", reason=str(exc))
    return result


def read_feed(entry: dict, pacer: Pacer, robots_get=None, get=None) -> dict:
    """订阅源（美通社按公司的 RSS）：读一次，条目是标题、网址、日期；不用模型。正文由采集那边按 body 决定读不读。"""
    if not robots_ok(entry["url"], pacer, robots_get):
        return {"status": "skipped", "reason": "robots 禁止"}
    pacer.wait(entry["url"])
    get = get or (lambda u: httpx.get(u, headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True))
    resp = get(entry["url"])
    if resp.status_code in (401, 403, 429):
        return {"status": "refused", "reason": f"HTTP {resp.status_code}"}
    items = read_rss(resp.text)
    return {"status": "read", "recognized": len(items), "items": items}
