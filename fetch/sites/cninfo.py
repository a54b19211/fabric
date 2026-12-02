"""巨潮资讯网（cninfo.com.cn）A 股公告：名单上沪深 A 股药企，每家 2024-01-01 起的全部公告（M50）。

接口（2026-12-01 只读试读核过）：
  - 公告列表：POST http://www.cninfo.com.cn/new/hisAnnouncement/query，表单 stock="代码,机构编号"、column=sse|szse、
    tabName=fulltext、pageNum、pageSize=30、seDate="起~止"（含两头）；回 JSON：totalAnnouncement（带同样日期条件的总数）、
    hasMore、announcements（没有结果时是 null）。每页 30 条，从新到旧，翻到 hasMore 为假；回的 totalpages 比实际少一页，不用它。
    机构编号不对或缺，不报错、回 0 条：所以缺编号的先从股票清单补。
  - 机构编号：GET http://www.cninfo.com.cn/new/data/szse_stock.json（沪深北合一，约 6,300 行 {code, orgId, zwjc}），一个请求。
  - PDF：http://static.cninfo.com.cn/ + 列表行的 adjunctUrl；announcementTime 是北京时间零点的毫秒时间戳。
一家公司一组（fetch.site_crawler 的分组读取，同港交所）：每家开头 GroupStart，再 GroupInfo（站上总数），再一条公告一条记录，
PDF 作附件。回填翻到底；日常（api["daily"]）每家只读最新一页。
标题预筛（产品 12-02，fetch/sites/cninfo_titles.py）：程序性公告（治理、理财、担保、法律意见书、股份变动……）照存公告本身、
PDF 网址照记，但不挂附件：PDF 不下载、不进附件解析；这种记录的原始字段里多 title_screen="procedural" 和中的词 title_screen_word
（实质公告的记录和以前一样，不加栏，重读不出新版本）。
api["screen_titles"] 设 False 就全部照旧带 PDF。
礼貌：列表、股票清单、PDF 共用 cninfo.com.cn 一个限速门（fetch/catalog.py，5 秒），不并发；回填只在北京 22:00–次日 07:00
（ops/recollect.py WINDOWS；按名单补采 ops/cninfo_by_list.py 同一个时段）。403、412、429、验证页（回的不是 JSON）、PDF 位置回了网页：立即停（site_refused），不换读法。
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger

from fetch import listed, transport
from fetch.sites import cninfo_titles
from store.record_models import FabricError, GroupInfo, GroupStart, ItemUnreadable

SITE_KEY = "cninfo"
REFUSED = (403, 412, 429)  # 站点拒绝：立即停（G11）；429 是 transport 重发用完以后还是 429
BEIJING = timezone(timedelta(hours=8))
COLUMN = {"SSE": "sse", "SZSE": "szse"}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
           "Referer": "http://www.cninfo.com.cn/new/disclosure", "X-Requested-With": "XMLHttpRequest"}


def _plain(value) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value or "")).split())


def _day(millis) -> str:
    """毫秒时间戳（北京时间零点）→ "YYYY-MM-DD"（北京日期）；认不出来返回空串。"""
    try:
        return datetime.fromtimestamp(int(millis) / 1000, BEIJING).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _check(response, what: str) -> None:
    if response.status_code in REFUSED:
        raise FabricError("site_refused", f"巨潮 {what} 被站点拒绝：HTTP {response.status_code}")
    response.raise_for_status()
    if response.content.lstrip()[:1] == b"<":  # 要 JSON 回的是网页：验证页之类，也停
        raise FabricError("site_refused", f"巨潮 {what} 回的不是 JSON 而是网页，疑似验证页")


def _parse_row(row: dict, company: dict, api: dict) -> dict:
    """列表的一行 → 一条公告。列表行的全部栏目原样带上（进正文一栏一行），再加上我们自己的几栏。
    记录号：公司代码加公告编号（联名公告每家各存一份，每家的“站上条数＝已存”才对得上）。"""
    announcement_id = str(row.get("announcementId") or "")
    adjunct = (row.get("adjunctUrl") or "").strip()
    pdf_url = api["pdf_base"] + adjunct.lstrip("/") if adjunct else ""
    title = _plain(row.get("announcementTitle"))
    kind, word = cninfo_titles.screen(title) if api.get("screen_titles", True) else (cninfo_titles.SUBSTANCE_KIND, "")
    attach = bool(pdf_url) and kind == cninfo_titles.SUBSTANCE_KIND  # 程序性公告：PDF 网址照记，不挂附件（不下载、不解析）
    return {
        **row,
        "record_key": f"{company['code']}:{announcement_id}",
        "title": title,
        "publish_date": _day(row.get("announcementTime")),
        "stock_code": str(company["code"]),
        "stock_name": row.get("secName") or "",
        "announcement_id": announcement_id,
        "announcement_time": _day(row.get("announcementTime")),
        "pdf_url": pdf_url,
        "attachment_links": [{"url": pdf_url, "name": f"{announcement_id}.PDF"}] if attach else [],
        # 程序性的才多这两栏：实质公告的记录和预筛以前一个字不差，重读不出新版本
        **({"title_screen": kind, "title_screen_word": word} if kind == cninfo_titles.PROCEDURAL_KIND else {}),
    }


CACHE_ENV = "DATAFABRIC_CNINFO_ORG_CACHE"  # 机构编号缓存文件的路径（测试用）；不给就放在原件目录 RAW_DIR/cninfo 下
CACHE_DAYS = 7


def _cache_path() -> Path:
    given = (os.environ.get(CACHE_ENV) or "").strip()
    if given:
        return Path(given)
    from settings import APP

    return Path(APP.RAW_DIR) / "cninfo" / "org_ids.json"


def _cached_table() -> dict[str, str]:
    """上一次读股票清单存下的 {代码: 机构编号}；没有、过了 7 天、读不了都是空。回填一段一段读，每段都重读 600 KB 的清单是浪费
    （一晚上几百段），ready 的每段请求数上限也容不下这一个。"""
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        if time.time() - float(data["fetched"]) < CACHE_DAYS * 86400:
            return {str(k): str(v) for k, v in data["ids"].items()}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _save_table(table: dict[str, str]) -> None:
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched": time.time(), "ids": table}, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:  # 存不下不影响这一次读取
        logger.warning(f"[CNINFO] 机构编号缓存写不下：{exc}")


def _org_ids(api: dict, companies: list[dict]) -> dict[str, str]:
    """每家公司的机构编号：名单里有的用名单的；缺的先看缓存，缓存里也没有才发 1 个请求读巨潮股票清单补（不写回名单）。"""
    ids = {str(c["code"]): c["cninfo_org_id"] for c in companies if c.get("cninfo_org_id")}
    missing = [str(c["code"]) for c in companies if str(c["code"]) not in ids]
    if not missing:
        return ids
    table = _cached_table()
    if any(code not in table for code in missing):
        try:
            response = transport.get(api["stock_list_url"], headers=HEADERS, timeout=httpx.Timeout(30, connect=5), cap=8 * 1024 * 1024, tries=1)
            _check(response, "股票清单")
            table = {str(item["code"]): item["orgId"] for item in response.json()["stockList"] if item.get("orgId")}
            _save_table(table)
        except FabricError:
            raise
        except Exception as exc:  # noqa: BLE001 -- 读不到清单：缺编号的公司都记读不到，已有编号的照读
            logger.warning(f"[CNINFO] 股票清单读取失败：{type(exc).__name__} {exc}")
            return ids
    return {**{code: table[code] for code in missing if code in table}, **ids}


def _page(api: dict, company: dict, org_id: str, number: int, last_day: str) -> dict:
    """这家公司的第 number 页（30 条）。读不到抛 FabricError("source_read_failed")；被拒抛 "site_refused"。"""
    who = f"{company.get('name_cn') or company.get('name')}({company['code']})"
    form = {"pageNum": number, "pageSize": api["page_size"], "column": COLUMN[company.get("exchange", "SSE")], "tabName": "fulltext",
            "plate": "", "stock": f"{company['code']},{org_id}", "searchkey": "", "secid": "", "category": "", "trade": "",
            "seDate": f"{api['since']}~{last_day}", "sortName": "", "sortType": "", "isHLtitle": "true"}
    try:
        response = transport.post_form(api["list_url"], form, headers=HEADERS, timeout=httpx.Timeout(30, connect=5), tries=1)
        transport.note_list()
        _check(response, f"{who} 第 {number} 页")
        body = response.json()
        return {"total": int(body["totalAnnouncement"]), "more": bool(body.get("hasMore")), "rows": body.get("announcements") or []}
    except FabricError:
        raise
    except Exception as exc:  # noqa: BLE001 -- 网络、状态码、不是 JSON，都按“这家没读到”报，带上原因
        raise FabricError("source_read_failed", f"巨潮 {who} 第 {number} 页读取失败：{type(exc).__name__} {exc}"[:300]) from exc


def _try_page(api: dict, company: dict, org_id: str, number: int, last_day: str):
    """(页, None) 或 (None, 这一页读不到的原因)。被站点拒绝不在这里吞，直接往上抛。"""
    try:
        return _page(api, company, org_id, number, last_day), None
    except FabricError as exc:
        if exc.code == "site_refused":
            raise
        return None, exc


def _company_rows(api: dict, company: dict, org_id: str, first: dict, last_day: str, resume_at: int):
    """这家公司的公告一条一条给（第 1 页已经读了）。翻到 hasMore 为假；日常只给第 1 页。
    resume_at：续读位置在这家的第几条，前面的整页上一段读过了，不再翻，给 None 占位，从那一页读起。"""
    code, size = str(company["code"]), api["page_size"]
    limit = math.ceil(first["total"] / size) + 2  # 防死循环：总页数再加两页
    page, index, read, seen = first, 1, 0, set()
    skip_to = resume_at // size + 1
    if 1 < skip_to <= limit - 2:
        yield from [None] * ((skip_to - 1) * size)
        read, index = (skip_to - 1) * size, skip_to
        page, failed = _try_page(api, company, org_id, index, last_day)
        if failed:
            yield ItemUnreadable(f"{api['list_url']}?stock={code}&pageNum={index}", failed.message, group=code)
            return
    while True:
        for row in page["rows"]:
            found = _parse_row(row, company, api)
            if found["announcement_id"] not in seen:  # 读的中途有新公告，后面的行往后挪，同一条又出现在下一页
                seen.add(found["announcement_id"])
                read += 1
                yield found
        if api.get("daily") or not page["more"] or not page["rows"] or index >= limit:
            break
        index += 1
        page, failed = _try_page(api, company, org_id, index, last_day)
        if failed:
            yield ItemUnreadable(f"{api['list_url']}?stock={code}&pageNum={index}", failed.message, group=code)
            return
    if not api.get("daily") and read < first["total"]:
        yield ItemUnreadable(f"{api['list_url']}?stock={code}", f"列表只读到 {read}/{first['total']} 条", group=code)


def fetch_cninfo_announcements(api: dict, start: int = 0):
    """从第 start 家公司读起，一条一条给。每家公司先给 GroupStart（再发请求），再 GroupInfo（站上总数），再翻页给公告。
    读不到的公司给一个 ItemUnreadable（带公司代码）接着读下一家；被拒绝抛 FabricError("site_refused")。"""
    companies = api.get("companies") or listed.cninfo_companies()
    org_ids = _org_ids(api, companies[start:]) if start < len(companies) else {}
    last_day = api.get("to_date") or datetime.now(BEIJING).strftime("%Y-%m-%d")
    logger.info(f"[CNINFO] 公司数量: {len(companies)}，从第 {start} 家读起")
    for number in range(start, len(companies)):
        company = companies[number]
        code, name = str(company["code"]), company.get("name_cn") or company.get("name") or ""
        yield GroupStart(number)
        org_id = org_ids.get(code)
        if not org_id:
            yield ItemUnreadable(f"{api['stock_list_url']}#{code}", f"巨潮机构编号查不到：{name}({code})", group=code)
            continue
        first, failed = _try_page(api, company, org_id, 1, last_day)
        if failed:
            yield ItemUnreadable(f"{api['list_url']}?stock={code}", failed.message, group=code)
            continue
        yield GroupInfo(number, code, name, first["total"], 0, {"org_id": org_id})
        resume_at = 0 if api.get("daily") or number != start else int(api.get("group_resume_at") or 0)
        yield from _company_rows(api, company, org_id, first, last_day, resume_at)


CONFIG = {
    "name": "巨潮资讯（沪深 A 股公告）",
    "source_type": "api",
    "api_fetcher": fetch_cninfo_announcements,
    "by_group": True,  # 一家公司一组：续读位置记第几家公司；对账按公司（fetch/group_counts.py）
    "api": {
        "list_url": "http://www.cninfo.com.cn/new/hisAnnouncement/query",
        "stock_list_url": "http://www.cninfo.com.cn/new/data/szse_stock.json",
        "pdf_base": "http://static.cninfo.com.cn/",
        "since": "2024-01-01",
        "to_date": "",  # 空 = 读取当天（北京时间）
        "page_size": 30,
        "companies": None,  # 每次读取时从 fetch.listed.cninfo_companies() 取（M46 的名单；没有名单就抛 listed_missing）
        "screen_titles": True,  # 标题预筛：程序性公告不挂 PDF（fetch/sites/cninfo_titles.py）
    },
    "uid_field": "record_key",
    "extra_fields": {"stock_code": "stock_code", "stock_name": "stock_name", "org_id": "orgId", "announcement_id": "announcement_id",
                     "announcement_time": "announcement_time", "pdf_url": "pdf_url"},
    "field_map": {"title": "title", "publish_date": "publish_date", "summary": "announcementTypeName", "source_url": "pdf_url",
                  "stock_code": "stock_code", "stock_name": "stock_name"},
}
