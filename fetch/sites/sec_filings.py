"""SEC EDGAR 的 filing 原文：生物医药公司的定期报告 10-K / 10-Q / 20-F。8-K、6-K 见 fetch/sites/sec_8k.py（同一个读取函数）。

读法（都是 SEC 公开的官方地址）：company_tickers.json 把股票代码换成 CIK；data.sec.gov/submissions 给出一家公司最近的
filing 清单（新的在前）；Archives 里取 filing 的主文件（HTML），转成文字。8-K 的新闻稿在附件 EX-99 里，一并取。
一家公司一组（by_group）：续读位置记第几家，每家各自“读到已存的就停”，一个周期每家最多读最新 10 份（fetch/windows.py）。

SEC 的要求：请求头 User-Agent 要写明是谁（项目名 + 邮箱，DATAFABRIC_SEC_USER_AGENT 可改），每秒不超过 10 个请求
（来源目录里 sec.gov 的间隔是 1 秒）。单条原件上限 1 MiB：转成文字后还超过的（大公司的年报）记为读不到，不截断。

续读：续读位置只记到第几家公司和这家里第几份，公共读法从这一家的第一份起重放，前面读过的几份要丢掉。一份 filing 要请求主文件、
附件目录、各个 EX-99，每个请求间隔 1 秒，一份约 3 秒；回填时一家公司有几十份（8-K、6-K），重放用完一段的时限（120 秒），
一份新的都没存，位置原地不动（no_progress，2026-12-01 sec-8k 读 2 段存了 44 条后卡住，请求全是 200）。所以读下来的 filing
（和“超过 1 MiB 读不到”的结论）按 cache_seconds 存在临时目录里，同一个周期各段重放读缓存，不再请求。
"""
import json
import os
import re
import tempfile
import time
import warnings
from pathlib import Path

from bs4 import BeautifulSoup, Comment, XMLParsedAsHTMLWarning

from fetch import listed, transport
from fetch.api_fields import record
from store.record_models import MAX_RECORD_BYTES, FabricError, GroupInfo, GroupStart, ItemUnreadable

SITE_KEY = "sec_filings"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data/"
SUBMISSIONS = "https://data.sec.gov/submissions/"
REFUSED = (403, 412)  # 站点拒绝：立即停（G11）
_BLOCKS = ["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"]  # 单元格里有这些的行，不当一行写
_CONTAINERS = _BLOCKS + ["tr", "td", "th", "tbody", "thead", "tfoot", "ul", "ol", "body", "html", "section", "center",
                         "blockquote", "pre"]
# filing 自己的章节行（“PART II”“Item 1A. Risk Factors”）写成二级标题；目录表格里的同名行（带 | ）不算
_SECTION = re.compile(r"(?i)(?:PART\s+[IV]+(?:\s|$)|Item\s+\d+[A-Z]?\.\s+\S)")  # 只有“Item 1.”没有名字的是目录格子
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)  # inline XBRL 的 filing 带 XML 声明，照 HTML 读
_EXHIBIT_99 = re.compile(r"(?i)ex[a-z]*[-_]?99.*\.htm$")
# 美股上市的生物医药公司（股票代码）；外国公司报 20-F
TICKERS = ["PFE", "MRK", "LLY", "ABBV", "BMY", "AMGN", "GILD", "REGN", "VRTX", "BIIB", "MRNA", "JNJ", "AZN", "NVS",
           "GSK", "SNY", "NVO", "TAK", "BNTX", "ONC", "ZLAB", "LEGN", "HCM", "ALNY", "INCY", "BMRN", "NBIX", "UTHR",
           "EXEL", "JAZZ", "IONS", "SRPT", "INSM", "ARGX", "ROIV"]


def _get(url, cap=48 * 1024 * 1024):
    agent = os.environ.get("DATAFABRIC_SEC_USER_AGENT", "DataFabric-Research noreply@anthropic.com")
    response = transport.get(url, headers={"User-Agent": agent}, timeout=60, cap=cap)
    if response.status_code in REFUSED:
        raise FabricError("site_refused", f"SEC 被站点拒绝：HTTP {response.status_code}")
    response.raise_for_status()
    return response


def html_text(html) -> str:
    """HTML → 一块一段的文字，一个字不丢：块（p / div / li / 标题 / 单元格…）各成段，块里直接写的文字也成段；
    单元格里没有别的块的表格行写成一段，单元格用 | 隔开。"""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "head", "ix:header"]):
        tag.decompose()
    lines = []
    _blocks(soup, lines)
    return "\n\n".join("## " + line if len(line) < 150 and " | " not in line and _SECTION.match(line) else line
                         for line in lines)


def _blocks(node, lines):
    """node 里的文字按文档顺序放进 lines：遇到块就先把攒着的行内文字收成一段，再进块里读。"""
    inline = []

    def flush():
        line = " ".join(" ".join(inline).split())
        inline.clear()
        if line:
            lines.append(line)

    for child in node.children:
        name = getattr(child, "name", None)
        if name is None:
            if not isinstance(child, Comment):
                inline.append(str(child))
        elif name == "tr" and not child.find(_BLOCKS):
            flush()
            cells = [" ".join(cell.get_text(" ").split()) for cell in child.find_all(["td", "th"])]
            inline.append(" | ".join(cell for cell in cells if cell))
            flush()
        elif name == "br":
            flush()
        elif name in _CONTAINERS or child.find(_CONTAINERS):
            flush()
            _blocks(child, lines)
        else:
            inline.append(child.get_text(" "))
    flush()


def _cache_file(api, row):
    if not api.get("cache_seconds"):
        return None
    folder = Path(api.get("cache_dir") or Path(tempfile.gettempdir()) / "fabric-sec-filings")
    return folder / f"{api['site']}-{'ex' if api.get('exhibits') else 'main'}-{row['accessionNumber']}.json"


def _cached(path, seconds):
    """缓存里这份 filing 的结论 {"record": 记录} 或 {"unreadable": (网址, 原因)}；没有、过期、坏了都是 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - data["fetched"] <= seconds and (isinstance(data.get("record"), dict) or isinstance(data.get("unreadable"), list)):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _keep(path, verdict):
    """存缓存（先写临时文件再改名，读的人不会看到半份）；存不下不影响读取。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({"fetched": time.time(), **verdict}, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass


def _filing_cached(api, company, cik, row, ticker=""):
    """_filing 加一层缓存：api 里配了 cache_seconds，同一周期各段重放到这一份时读缓存。只缓存读成的和“超过 1 MiB”这两种
    确定的结论；网络之类取不到的不缓存（下一段再试）。"""
    path = _cache_file(api, row)
    if path and (kept := _cached(path, api["cache_seconds"])) is not None:
        if "record" in kept:
            return kept["record"]
        raise ItemUnreadable(kept["unreadable"][0], kept["unreadable"][1], group=ticker or None)
    try:
        found = _filing(api, company, cik, row, ticker)
    except ItemUnreadable as unread:
        if path and "1 MiB" in unread.reason:
            _keep(path, {"unreadable": [unread.url, unread.reason]})
        raise
    if path:
        _keep(path, {"record": found})
    return found


def _filing(api, company, cik, row, ticker=""):
    """一份 filing → 一条记录；主文件读不到或太大，抛 ItemUnreadable（带公司代码）。取不到的先再试一次（网络之类的偶发）；
    转成文字后超过 1 MiB 的是"读不到"（不进缺口），别的原因取不到的写明原因、算缺口（M48 裁定 2）。"""
    base = f"{ARCHIVES}{cik}/{row['accessionNumber'].replace('-', '')}/"
    url = base + row["primaryDocument"]
    for attempt in (1, 2):
        try:
            body = html_text(_get(url).content)
            if api.get("exhibits"):
                names = [item["name"] for item in _get(base + "index.json").json()["directory"]["item"]]
                for name in sorted(n for n in names if _EXHIBIT_99.search(n)):
                    body += f"\n\n## Exhibit 99 ({name})\n\n" + html_text(_get(base + name).content)
            break
        except FabricError:
            raise
        except Exception as exc:  # noqa: BLE001 -- 网络、状态码、格式：再试一次，还不行这一份读不到，接着读下一份
            if attempt == 2:
                raise ItemUnreadable(url, f"SEC filing 取不到：{type(exc).__name__}", group=ticker or None) from None
    items = f"，Items {row['items']}" if row.get("items") else ""
    title = f"{company} {row['form']}（{row.get('reportDate') or row['filingDate']}{items}）"
    markdown = f"# {title}\n\n{body}"
    if len(json.dumps(markdown, ensure_ascii=False).encode()) > MAX_RECORD_BYTES - 4096:
        raise ItemUnreadable(url, f"filing 转成文字后 {len(markdown)} 字，超过单条 1 MiB 上限，没有存", group=ticker or None)
    return record(api["site"], row["accessionNumber"], title, row["filingDate"], markdown, url,
                  category="公司披露", summary=row.get("primaryDocDescription") or row["form"],
                  extra={k: row.get(k) for k in ("form", "accessionNumber", "filingDate", "reportDate", "items")}
                  | {"cik": str(cik), "company": company, "ticker": ticker})


def _base_form(form) -> str:
    """修订件（8-K/A、6-K/A）和原件按同一种表单算（M48 裁定 1：也采）。"""
    form = form or ""
    return form[:-2] if form.endswith("/A") else form


def _wanted(api, data) -> list[dict]:
    """这家 since 以后、forms 里（含修订件）的 filing，新的在前。data 是 submissions 接口的回应；最近清单（recent）往前
    翻不到 since 时，把历史分片（filings.files，filingTo 不早于 since 的）也读出来数。"""
    since, filings = api.get("since", "2025-01-01"), data["filings"]
    tables = [filings["recent"]]
    dates = filings["recent"].get("filingDate") or []
    if dates and min(dates) > since:
        for shard in sorted(filings.get("files") or [], key=lambda item: item.get("filingTo", ""), reverse=True):
            if shard.get("filingTo", "") >= since:
                tables.append(_get(SUBMISSIONS + shard["name"]).json())
    rows = []
    for table in tables:
        for i in range(len(table.get("form") or [])):
            row = {key: values[i] for key, values in table.items() if isinstance(values, list) and i < len(values)}
            if _base_form(row["form"]) in api["forms"] and row["filingDate"] >= since:
                rows.append(row)
    return sorted(rows, key=lambda row: row["filingDate"], reverse=True)


def _companies(api) -> list[dict]:
    """要读的公司 [{"ticker", "cik"}]：配置里给了 tickers（字符串或字典）用它，不然取统一名单（fetch.listed，M46 的清单；清单不在退回写死的代码）。"""
    given = api.get("tickers")
    if given is None:
        return listed.sec_companies()
    return [item if isinstance(item, dict) else {"ticker": item, "cik": None} for item in given]


def _resolve(company, tickers) -> tuple | None:
    """(CIK, 公司名)；名单里有 CIK 就直接用（不取 company_tickers.json）；没有才用代码换，查不到是 None。"""
    if company.get("cik"):  # 有 CIK：公司名从 submissions 回应里取
        return company["cik"], None
    found = tickers().get(company["ticker"])
    return (found["cik_str"], found["title"]) if found else None


def _ticker_table():
    """company_tickers.json 取一次（要用到时才取）。"""
    cache = {}

    def table():
        if not cache:
            cache.update({row["ticker"]: row for row in _get("https://www.sec.gov/files/company_tickers.json").json().values()})
        return cache

    return table


def iter_sec_filings(api, start=0):
    """从第 start 家公司读起：每家先给 GroupStart，再给 GroupInfo（这家 since 以后、forms 里的 filing 站上有几份），
    再从新到旧给 filing。日常（api["daily"]，读取方在增量读取时传）每家只给最新 per_company 份；回填、第一周期给全部。"""
    companies, tickers = _companies(api), _ticker_table()
    for number in range(start, len(companies)):
        company = companies[number]
        ticker = company["ticker"]
        yield GroupStart(number)
        try:
            resolved = _resolve(company, tickers)
        except FabricError:
            raise
        except Exception as exc:  # noqa: BLE001 -- 取不到代码对照表：这家读不到，接着下一家
            yield ItemUnreadable("https://www.sec.gov/files/company_tickers.json", f"SEC 代码对照表读取失败：{type(exc).__name__}", group=ticker)
            continue
        if resolved is None:
            yield ItemUnreadable(ticker, "SEC 公司代码查不到 CIK", group=ticker)
            continue
        cik, title = resolved
        url = f"{SUBMISSIONS}CIK{int(cik):010d}.json"
        try:
            data = _get(url).json()
            wanted = _wanted(api, data)
        except FabricError:
            raise
        except Exception as exc:  # noqa: BLE001 -- 这家公司读不到：记下，接着读下一家
            yield ItemUnreadable(url, f"SEC 公司 filing 清单读取失败：{type(exc).__name__}", group=ticker)
            continue
        name = title or data.get("name") or ticker
        yield GroupInfo(number, ticker, name, len(wanted), 0, {"cik": str(cik)})
        for row in wanted[:api.get("per_company") if api.get("daily") else None]:
            try:
                yield _filing_cached(api, name, cik, row, ticker)
            except ItemUnreadable as unread:
                yield unread


def official_site_total(api) -> int:
    """ops/coverage.py --official：名单里每家这些表单 since 以后的份数之和。每家 1 个 submissions 请求（有历史分片再加）。
    任何一家取不到就抛异常（调用方记 unknown）。"""
    tickers, total = _ticker_table(), 0
    for company in _companies(api):
        resolved = _resolve(company, tickers)
        if resolved is None:
            raise ValueError("SEC 公司代码查不到 CIK：" + company["ticker"])
        total += len(_wanted(api, _get(f"{SUBMISSIONS}CIK{int(resolved[0]):010d}.json").json()))
    return total


CONFIG = {
    "name": "SEC EDGAR 定期报告（10-K / 10-Q / 20-F）",
    "source_type": "api",
    "url_pattern": "sec.gov",
    "by_group": True,
    "api": {"site": SITE_KEY, "forms": ["10-K", "10-Q", "20-F"], "since": "2025-01-01", "per_company": 10},
    "api_fetcher": iter_sec_filings,
}
