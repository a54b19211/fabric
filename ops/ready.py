"""全修好闸门：对清单（fetch/plates.json）里一档的每个入口，在隔离库里做"头、深、稳"三连，一个站一个站来，不并发（M39）。

干什么：把"所有采集器修好"变成一条命令的输出。每个入口读三次，都不失败才算这个入口过了；该档的入口全过了，最后一行 ready 才是 true。
  读一段、存版本走 ops/read_leg.py 的读一段（read_one_leg，经 ops/recollect.py 的 inline_job），访问间隔沿用各站现有的限速，不调小。
  只写隔离库，不碰正式库；不并发；不给 412、403 加重试，也不绕。
怎么跑（仓库根目录，一定经 scripts/fabric.sh；库名必须显式给 fabric_check，给 fabric 或不给都拒绝）：
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/ready.py --tier must          必采档的每个入口（--tier should、--tier may 也可以）
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/ready.py --watch fda-press    只做这个计划（任何档的非 off 计划；M39-R5，新开一个入口前先过一次）
  --tier 和 --watch 二选一。off 档的入口不在三连里：--watch 指定 off 档的计划拒绝（{"error": "off_tier_watch"}，退出码 2）。
先决条件：
  - FABRIC_DB 必须是 fabric_check，否则最后一行 {"error": "FABRIC_DB_must_be_fabric_check"}、退出码 2，什么库都没碰（检查在导入业务模块之前）；
    连接串不是指向它的（没经 scripts/fabric.sh）报 FABRIC_DB_mismatch，同样退出码 2。
  - 开头先跑 ops/preflight.py 的自检（国内站点必须直连），有不符就退出（退出码 1），不发请求。
三连（对一个入口）：
  1 头　从头读一段，最多 5 条。不失败，读到至少 1 条（回执 adopted_count >= 1）；站上明说 0 行的页签算通过（回执 source_total == 0）。
        列表网页站点顺手核每页行数：第 1 页实际列出的行数（回执 first_page_rows）和站点配置里的 page_size 不一样，这个入口记失败，
        原因 page_size_mismatch，后面带 {"page_size": 配置值, "first_page_rows": 实际值}；配置里没写 page_size 的不核。
        还核翻页器有没有上限：总数 ÷ 每页条数（向上取整）比控件上显示的最后一页（回执 last_page）多，记失败，原因 pager_capped，
        后面带 {"total", "page_size", "last_page"}（读取层遇到同样的情形也报这个错误码，闸门原样带出）；三个数缺任何一个不判。
  2 深　从深位置续读一段，最多 3 条；不失败，读到至少 1 条，回执 list_requests 不超过 5（选年度点查询也照实算，不扣）。
        站上总数不到 5 条的入口直接算通过。
        深位置：总数取头那一段回执的 source_total；每页行数取站点配置的 page_size，没有就用头记下的 first_page_rows（列表数据直读的
        表格类来源 cde_gs、cde_xxgk、cde_ftjpz，页面控件固定每页 50 行）；页数 = ceil(总数 ÷ 每页行数)；深的页 =
        min(max(1, floor(0.8 × 页数)), 控件上显示的最后一页)，页从 1 数（和 read_leg 的 --page 一致）。网页列表站点用 --page 的读法；
        表格类来源的续读位置是行序，从 (深的页 - 1) × 50 行起读。没有总数的列表（NMPA）依次试第 15、8、4、2 页（不超过控件显示的
        最后一页），取第一个翻得到的：试探到的页读不到（list_empty，或读到 0 条）不算失败，换下一个；全部都读不到，是只有一页，"深"算通过。
        按更新时间窗口或接口翻页的来源（ClinicalTrials、完整回应函、召回：不是网页列表站点，或站点配置是接口）改成连读 3 段，接着头那一段
        的续读位置往后读，每段最多 3 条，每段请求数不超过 2。
  3 稳　把"头"原样再读一遍，看同一条内容读两次是不是一样（M39-R1 第三次验收之后改写）。"头"存下的每一条记录（页面、附件都算），"稳"里再读到它时
        不许出新版本，出了记失败 again_changed: <几条>（行里 again_changed 列出记录号）；"稳"里一条"头"存过的都没重读到，记失败
        again_no_overlap；"稳"里多出来的"头"没存过的记录逐条列在 again_new_records：页面是 not_in_head（站上新发了一条或列表顺序变了），
        "头"读过的页面的附件、"头"没存上但记了缺口的是 head_gap，两种都不判失败；"头"读过的页面的附件、"头"既没存又没记缺口的，算在
        again_changed 里判失败。头和稳存下的记录取自这两段运行的 version_ids（库里查，不改读取层）。
  1 头的附件（M39-R1）：头读到的页面带附件的，下载失败这一类的缺口（download_failed、not_a_file、attachment_timeout 等；not_attempted、
        too_large 不算）逐条列在 head_attachment_gaps；头里动手下过的附件（存上的加失败类缺口）一个都没存上的，头记失败 head_attachments_failed。
状态码的判法（组长统一定）：CDE 的访问挑战先回 202、再回 200 是正常流程。202 不算错，也不算成功，只照实记在 http_status 里；
  "有 200"才算有成功响应（发过请求的入口 http_status 里得有 "200"，否则记 no_success_response）；只有 412 或 403（出现任一次）记失败；
  其他非 2xx（404、5xx、error）不单独判失败（附件下载 404 之类会有），但读取本身失败（运行状态 failed，或带错误码的部分完成，items_unread 除外）就是失败。
请求上限：每个入口三连合计不超过 40 次请求，超了记 too_many_requests（超了就不再往下读）。读不通（被站点拒绝等）如实报 false，
  不会把入口从清单里拿掉，也不重试。
输出：每个入口一行 {"watch_id","head","deep","again","requests","http_status","seconds","ok","error","head_attachment_gaps",
  "again_new_records","again_changed"}（后三个是清单，没有就是空清单，键始终在；M39-R2）；http_status 是三连各段回执
  （M35-R3）的状态码次数之和；error 是失败原因（字符串）或 null。最后一行 {"tier","entries","ok","failed","ready"}，--watch 时 tier 写
  "watch:<id>"。另存 /data/tmp/ready-<YYYYMMDD-HHMM>.json，写法 {"summary": 最后那一行, "rows": [每个入口那一行]}；不是必采档的结果
  （--tier should/may、--watch）文件名多一段 -<档位或 watch-id>，ops/recollect.py 的门（M39-R4）只认 summary.tier 是 must 的最近一份。
  闸门自己留完整日志（M39-R2）：这一遍的全部日志（屏幕上打的 stderr 和每一行结果）另存一份在结果文件旁边，同名、扩展名 .log。
退出码：ready 为 true 是 0，否则 1；参数不对、拒绝是 2。
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import read_leg, recollect  # noqa: E402  读一段、say、db_refusal 都用它们的，不复制一份

TIERS = ("must", "should", "may")
HEAD_RECORDS = 5  # 头：最多读几条
DEEP_RECORDS = 3  # 深：最多读几条（连读 3 段的，每段）
DEEP_LEGS = 3  # 按更新时间窗口或接口翻页的来源：连读几段
SMALL_TOTAL = 5  # 站上总数不到这么多条，深直接算通过
DEEP_AT = (8, 10)  # 站上总数的 80% 处
NO_TOTAL_PAGES = (15, 8, 4, 2)  # 没有总数的列表：依次试这几页，取第一个翻得到的
MAX_REQUESTS = 40  # 每个入口三连合计请求数上限
DEEP_LIST_REQUESTS = 5  # 深：走到续读位置的列表请求数上限（选年度点查询也照实算，不扣）
LEG_REQUESTS = 2  # 连读 3 段：每段请求数上限
# 分组读取的续读要先把这一页列表再取一遍才能接上：每段 1 个列表页 + 最多 2 个附件，所以巨潮每段上限放到 3（机构编号走缓存，不占请求）
LEG_REQUESTS_BY_SOURCE = {"cninfo": 3}
BLOCKED = ("412", "403")  # 出现任一次，这个入口记失败
TABLE_PAGE_ROWS = 50  # 表格类来源（fetch/json_list.py）页面控件固定每页 50 行


class Tally:
    """一个入口三连各段回执的请求数和状态码合计。"""

    def __init__(self):
        self.requests, self.receipts = 0, []

    def add(self, result: dict) -> None:
        cover = result.get("coverage") or {}
        self.requests += cover.get("requests") or 0
        if isinstance(cover.get("http_status"), dict):
            self.receipts.append(cover["http_status"])

    @property
    def status(self) -> dict:
        return recollect.add_status(self.receipts)

    def problem(self) -> str | None:
        """出现过 412 或 403，或请求数超了：记失败的原因，没有是 None。被拒绝优先。"""
        codes = [code for code in BLOCKED if self.status.get(code)]
        if codes:
            return "blocked_http_" + "_".join(codes)
        return "too_many_requests" if self.requests > MAX_REQUESTS else None


def read(tally: Tally, request) -> dict:
    """读一段（ops/read_leg.py 的 read_one_leg），回执记进 tally。"""
    result = read_leg.read_one_leg(request)
    tally.add(result)
    return result


def cover_of(result: dict) -> dict:
    return result.get("coverage") or {}


def leg_error(result: dict) -> str | None:
    """这一段读取失败的原因：运行状态不是 completed、partial，或带错误码（有条目读不到 items_unread 不算：读到底了，只是几条读不到）。"""
    error = result.get("error")
    code = (error.get("code") if isinstance(error, dict) else str(error)) if error else None
    if result.get("state") not in ("completed", "partial"):
        return code or f"state_{result.get('state')}"
    return None if code in (None, "items_unread") else code


def make_request(source: str, query: str, records: int, continuation=None):
    from store.record_models import FetchRequest

    return FetchRequest(source_id=source, query=query, max_records=records, deadline_seconds=read_leg.LEG_SECONDS,
                        continuation=continuation)


def page_size_error(source: str, cover: dict) -> str | None:
    """列表网页站点：第 1 页实际列出的行数和站点配置里的 page_size 不一样。期望的第 1 页行数是 min(page_size, 站上总数)：总数不到一页时，
    第 1 页的行数等于总数就对（总数取头那一段回执的 source_total，没有就按 page_size 比）。配置里没写的不核；这一段没记第 1 页的行数
    （不是从第 1 页读起）不核。"""
    from fetch.site_profiles import SITE_PROFILES

    size, first, total = SITE_PROFILES.get(source, {}).get("page_size"), cover.get("first_page_rows"), cover.get("source_total")
    expected = min(size, total) if size and isinstance(total, int) else size
    if size and first is not None and first != expected:
        return "page_size_mismatch " + json.dumps({"page_size": size, "first_page_rows": first})
    return None


def pager_error(source: str, cover: dict) -> str | None:
    """翻页器有上限：头那一段回执里总数 ÷ 每页条数（向上取整）比控件显示的最后一页（last_page）多。三个数缺任何一个不判。"""
    total, last = cover.get("source_total"), cover.get("last_page")
    per_page = rows_per_page(source, deep_kind(source), cover)
    if total and last and per_page and -(-total // per_page) > last:
        return "pager_capped " + json.dumps({"total": total, "page_size": per_page, "last_page": last})
    return None


def step_head(tally: Tally, request, source: str):
    """头：(这一段的结果, 失败原因或 None)。"""
    result = read(tally, request)
    error = leg_error(result)
    if error == "pager_capped":  # 读取层判的：原话已带总数、每页条数、翻得到的最后一页
        return result, result["error"]["message"]
    if error:
        return result, f"head_failed: {error}"
    cover = cover_of(result)
    if not (cover.get("adopted_count", 0) >= 1 or cover.get("source_total") == 0):
        return result, "head_no_records"
    return result, page_size_error(source, cover) or pager_error(source, cover) or head_attachments_error(cover)


NOT_A_FAILURE = ("stored", "not_attempted", "too_large")  # 附件缺口里不算"下载失败这一类"的状态：存上的、额度用完没轮到的、超过大小上限的


def head_attachment_gaps(cover: dict) -> list:
    """头读到的页面带附件的：下载失败这一类的缺口（download_failed、not_a_file、attachment_timeout 等）逐条 {url, status, parent}（M39-R1 头）。"""
    return [{"url": item.get("url"), "status": item.get("status"), "parent": item.get("parent_record_id")}
            for item in cover.get("attachment_coverage") or [] if item.get("status") not in NOT_A_FAILURE]


def head_attachments_error(cover: dict) -> str | None:
    """头里动手下过的附件（存上的加下载失败类缺口）一个都没存上、全是失败类缺口：head_attachments_failed。有存上的、也有失败的，头照常过。"""
    items = cover.get("attachment_coverage") or []
    stored = [item for item in items if item.get("status") == "stored"]
    return "head_attachments_failed" if not stored and head_attachment_gaps(cover) else None


def db_records(source: str, query: str) -> dict:
    """这一入口刚读完的那一段运行存下（读到）的记录：{记录号: 版本号}（运行的 version_ids，没变的版本也在里面）。库里查，不改读取层：
    三连是一个接一个跑的，这个来源这个入口最近一次的采集运行就是刚读的那一段。没配资料库（单元测试）是空的。"""
    if not os.environ.get("DATAFABRIC_DATABASE_URL"):
        return {}
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        ids = conn.execute(text(
            "SELECT version_ids FROM fabric_runs WHERE source_id = :s AND kind = 'fetch' AND request_payload->>'query' = :q "
            "ORDER BY created_at DESC LIMIT 1"), {"s": source, "q": query}).scalar() or []
        found = conn.execute(text("SELECT source_record_id, version_id FROM fabric_versions WHERE version_id = ANY(:ids)"),
                             {"ids": list(ids)}).all()
    return {record: str(version) for record, version in found}


def leg_records(source: str, query: str, result: dict) -> dict:
    """这一段存下的记录 {记录号: 版本号}：结果里自带的（单元测试的替身）优先，没有就库里查。"""
    return result["records"] if "records" in result else db_records(source, query)


def analyse_again(head: dict, again: dict, head_cover: dict) -> tuple[list, list]:
    """稳（M39-R1）：(again_new_records 清单, again_changed 记录号清单)。
    头存下的记录在稳里出了别的版本：again_changed。稳里多出来的、头没存过的记录：页面是 not_in_head；头读过的页面的附件，头没存上但记了缺口
    （哪一类缺口都算）的是 head_gap；头读过的页面的附件、头既没存又没记缺口的，算 again_changed。头没读过的页面的附件：和它的页面一样，not_in_head。"""
    changed = sorted(record for record in head if record in again and head[record] != again[record])
    gap_ids = {item.get("record_id") for item in head_cover.get("attachment_coverage") or [] if item.get("status") != "stored"}
    new = []
    for record in sorted(set(again) - set(head)):
        parent, is_attachment = record.split("#attachment=", 1)[0], "#attachment=" in record
        if is_attachment and parent in head and record not in gap_ids:
            changed.append(record)
        elif is_attachment and parent in head:
            new.append({"record_id": record, "kind": "attachment", "why": "head_gap"})
        else:
            new.append({"record_id": record, "kind": "attachment" if is_attachment else "page", "why": "not_in_head"})
    return new, changed


def deep_kind(source: str) -> str:
    """深怎么做：legs 连读 3 段（接口、窗口来源）、rows 表格类来源按行序起读、pages 网页列表按页起读。"""
    from fetch.catalog import spec
    from fetch.site_profiles import SITE_PROFILES

    profile = SITE_PROFILES.get(source, {})
    if spec(source).plugin != "site_crawler" or profile.get("source_type") == "api":
        return "legs"
    return "rows" if profile.get("source_type") == "json_list" else "pages"


def is_small(cover: dict) -> bool:
    """站上总数不到 5 条：总数报了就看总数；没报的，头已经读到底了、列出的行数（没有就看读到的版本数）不到 5。"""
    total = cover.get("source_total")
    if isinstance(total, int):
        return total < SMALL_TOTAL
    if not cover.get("upstream_pagination_exhausted") or cover.get("next_continuation"):
        return False
    return (cover.get("rows_listed") if cover.get("rows_listed") is not None else cover.get("adopted_count", 0)) < SMALL_TOTAL


def rows_per_page(source: str, kind: str, cover: dict) -> int | None:
    """每页几行：表格类来源固定 50；网页列表取站点配置的 page_size，没有就用头记下的 first_page_rows。"""
    from fetch.site_profiles import SITE_PROFILES

    if kind == "rows":
        return TABLE_PAGE_ROWS
    return SITE_PROFILES.get(source, {}).get("page_size") or cover.get("first_page_rows")


def deep_page(total: int, per_page: int) -> int:
    """页数 = ceil(总数 ÷ 每页行数)；深的页 = max(1, floor(0.8 × 页数))，页从 1 数。"""
    pages = -(-total // per_page)
    return max(1, pages * DEEP_AT[0] // DEEP_AT[1])


def deep_pages(source: str, kind: str, cover: dict) -> tuple[list, bool]:
    """要试的深的页（从 1 数）和是不是在试探。有总数、知道每页几行：[min(深的页, 控件上显示的最后一页)]，不试探；
    没有总数：依次试 15、8、4、2（不超过控件显示的最后一页），取第一个翻得到的。"""
    total, per_page, last = cover.get("source_total"), rows_per_page(source, kind, cover), cover.get("last_page")
    if isinstance(total, int) and per_page:
        page = deep_page(total, per_page)
        return [min(page, last) if last else page], False
    return [page for page in NO_TOTAL_PAGES if not last or page <= last], True


def deep_continuation(source: str, query: str, kind: str, page: int):
    """第 page 页的续读位置（FetchContinuation）。表格类来源的续读位置是行序：跳到分页控件的第 page 页；网页列表和 --page 同一个换算。"""
    from store.record_models import FetchContinuation

    if kind == "rows":
        cursor = {"i": (page - 1) * TABLE_PAGE_ROWS, "a": 0, "p": 0}
    else:
        cursor = read_leg.start_continuation(source, query, page=page)
    return FetchContinuation(cursor=json.dumps(cursor), read_count=cursor["i"])


def deep_one(tally: Tally, source: str, query: str, kind: str, head: dict) -> str | None:
    """从深位置续读一段：不失败，读到至少 1 条，list_requests 不超过 5（选年度点查询也照实算）。
    试探时（没有总数）这一页翻不到（list_empty，或读到 0 条）不算失败，换下一个；全部都翻不到，是只有一页，算通过。"""
    pages, probing = deep_pages(source, kind, cover_of(head))
    for page in pages:
        result = read(tally, make_request(source, query, DEEP_RECORDS, deep_continuation(source, query, kind, page)))
        error, cover = leg_error(result), cover_of(result)
        if probing and (error == "list_empty" or (not error and not cover.get("adopted_count"))):
            if tally.problem():  # 被拒绝、请求数超了：不再试，原因由调用方记
                return None
            continue
        if error:
            return f"deep_failed: {error}"
        if not cover.get("adopted_count"):
            return "deep_no_records"
        if cover.get("list_requests", 0) > DEEP_LIST_REQUESTS:
            return f"deep_list_requests_over: {cover.get('list_requests')} > {DEEP_LIST_REQUESTS}"
        return None
    return None


def deep_legs(tally: Tally, source: str, query: str, head: dict) -> str | None:
    """连读 3 段：接着头那一段的续读位置往后读，每段最多 3 条；每段不失败、请求数不超过 2，合计读到至少 1 条。
    头已经读到底了（没有续读位置）没有更深的可读，算通过。"""
    from store.record_models import FetchContinuation

    after, adopted = cover_of(head).get("next_continuation"), 0
    for leg in range(1, DEEP_LEGS + 1):
        if not after:
            break
        result = read(tally, make_request(source, query, DEEP_RECORDS, FetchContinuation(**after)))
        error, cover = leg_error(result), cover_of(result)
        if error:
            return f"deep_failed: leg {leg}: {error}"
        limit = LEG_REQUESTS_BY_SOURCE.get(source, LEG_REQUESTS)
        if cover.get("requests", 0) > limit:
            return f"deep_leg_requests_over: leg {leg}: {cover.get('requests')} > {limit}"
        adopted += cover.get("adopted_count", 0)
        after = cover.get("next_continuation")
        if tally.problem():  # 被拒绝、请求数超了：不再往下读，原因由调用方记
            return None
    return None if adopted >= 1 or not cover_of(head).get("next_continuation") else "deep_no_records"


def step_deep(tally: Tally, source: str, query: str, head: dict) -> str | None:
    if is_small(cover_of(head)):
        return None  # 站上不到 5 条：没有"深"可言，直接通过
    kind = deep_kind(source)
    return deep_legs(tally, source, query, head) if kind == "legs" else deep_one(tally, source, query, kind, head)


def step_again(tally: Tally, request, source: str, query: str, head: dict, head_records: dict, found: dict) -> str | None:
    """稳（M39-R1）：把头原样再读一遍，看同一条内容读两次是不是一样。头存下的记录在稳里出了别的版本：again_changed: <几条>；稳里一条头存过的
    都没重读到（头存过记录的话）：again_no_overlap；稳里多出来的头没存过的记录列在 again_new_records，不判失败（站上新发了一条、列表顺序变了、
    头没存上的附件稳里存上了）。清单写进 found。"""
    result = read(tally, request)
    error = leg_error(result)
    if error:
        return f"again_failed: {error}"
    again_records = leg_records(source, query, result)
    found["again_new_records"], found["again_changed"] = analyse_again(head_records, again_records, cover_of(head))
    if found["again_changed"]:
        return f"again_changed: {len(found['again_changed'])}"
    if head_records and not set(head_records) & set(again_records):
        return "again_no_overlap"
    return None


def run_steps(tally: Tally, source: str, query: str, flags: dict, found: dict) -> str | None:
    """头、深、稳依次做，一步没过就停（后面的步骤是 false，不再读）；返回失败原因或 None。"""
    request, head, head_records = make_request(source, query, HEAD_RECORDS), {}, {}
    for name in flags:
        if name == "head":
            head, own = step_head(tally, request, source)
            found["head_attachment_gaps"] = head_attachment_gaps(cover_of(head))
            head_records = {} if own else leg_records(source, query, head)  # 头存下的记录：深读之前就要取（最近一段运行就是头）
        elif name == "deep":
            own = step_deep(tally, source, query, head)
        else:
            own = step_again(tally, request, source, query, head, head_records, found)
        error = tally.problem() or own  # 被拒绝、请求数超了，比这一步自己的失败原因优先
        if error:
            return error
        flags[name] = True
    return None


def check_entry(watch: dict) -> dict:
    """一个入口的三连：一步没过就停（后面的步骤是 false，不再读）。返回这个入口的一行。"""
    started, tally = time.monotonic(), Tally()
    source, query = watch["request"]["source_id"], watch["request"]["query"]
    flags, error = {"head": False, "deep": False, "again": False}, None
    found = {"head_attachment_gaps": [], "again_new_records": [], "again_changed": []}  # 三个清单，没有就是空的，键始终在（R2）
    try:
        error = run_steps(tally, source, query, flags, found)
    except Exception as exc:  # noqa: BLE001 -- 一个入口崩了也要出一行，后面的入口照做
        from fetch.site_crawler import _why

        error = "exception: " + _why(exc)
    status = tally.status
    if error is None and tally.requests > 0 and not status.get("200"):
        error = "no_success_response"  # 发过请求，却一个 200 都没有
    return {"watch_id": watch["id"], **flags, "requests": tally.requests, "http_status": status,
            "seconds": round(time.monotonic() - started, 1), "ok": error is None and all(flags.values()), "error": error, **found}


def summarize(label: str, rows: list) -> dict:
    failed = [row["watch_id"] for row in rows if not row["ok"]]
    return {"tier": label, "entries": len(rows), "ok": len(rows) - len(failed), "failed": failed,
            "ready": bool(rows) and not failed}


def result_path(label: str, when: datetime) -> Path:
    """/data/tmp/ready-<YYYYMMDD-HHMM>.json；不是必采档的（--tier should/may、--watch）多一段 -<档位或 watch-id>，
    门（ops/recollect.py）只认 summary.tier 是 must 的。"""
    tag = "" if label == "must" else "-" + label.replace(":", "-")
    return recollect.READY_DIR / f"ready-{when:%Y%m%d-%H%M}{tag}.json"


class LogTee:
    """闸门的完整日志（M39-R2）：这一遍的全部日志留一份在结果文件旁边。屏幕上照旧打。
    做法：进程的 stderr（loguru、scrapling 的日志都往那里写，浏览器子进程也是）接到一根管子，后台线程把读到的原样写回屏幕、同时存进一个
    临时文件；每一行结果（stdout）也追加进去。结束时把临时文件交给 finish(结果文件路径) 存成同名的 .log。出任何问题就退回"只打屏幕"，不拦闸门。"""

    def __init__(self):
        self.temp = self.thread = self.saved = None
        self.lines = []

    def start(self) -> None:
        import tempfile
        import threading

        try:
            self.saved, (reader, writer) = os.dup(2), os.pipe()
            self.temp = tempfile.TemporaryFile()
            os.dup2(writer, 2)
            os.close(writer)

            def pump():
                while True:
                    try:
                        chunk = os.read(reader, 65536)
                    except OSError:
                        return
                    if not chunk:
                        return
                    os.write(self.saved, chunk)
                    self.temp.write(chunk)

            self.thread = threading.Thread(target=pump, daemon=True)
            self.thread.start()
        except OSError:
            self.thread = None

    def line(self, data) -> None:
        """一行结果（行、汇总、拒绝）：屏幕上由 recollect.say 打，这里记进日志。"""
        self.lines.append(json.dumps(data, ensure_ascii=False))

    def finish(self, result_file) -> None:
        """还原 stderr，把日志存成结果文件旁边同名的 .log（结果没存上就存不了）。"""
        if self.thread is not None:
            sys.stderr.flush()
            os.dup2(self.saved, 2)
            self.thread.join(timeout=3)
            self.temp.flush()
        if result_file is None:
            return
        try:
            body = b""
            if self.temp is not None:
                self.temp.seek(0)
                body = self.temp.read()
            Path(result_file).with_suffix(".log").write_bytes(body + ("\n".join(self.lines) + "\n").encode("utf-8"))
        except OSError:
            pass


def save(label: str, summary: dict, rows: list) -> Path | None:
    """另存结果文件，返回路径；存不上是 None。"""
    path = result_path(label, datetime.now())
    try:
        path.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        return None
    return path


def select(args):
    """要三连的入口：(清单项列表, 标签, 拒绝的原因或 None)。"""
    from fetch import plates
    from fetch.catalog import WATCHES

    watches, items = {watch["id"]: watch for watch in WATCHES}, plates.load()["plates"]
    if args.watch:
        item = next((entry for entry in items if entry["watch_id"] == args.watch), None)
        if item is None or args.watch not in watches:
            return [], "", {"error": "unknown_watch", "watch_ids": [args.watch]}
        if item["tier"] == "off":  # 不采的入口不在三连里
            return [], "", {"error": "off_tier_watch", "watch_ids": [args.watch]}
        return [watches[args.watch]], f"watch:{args.watch}", None
    return [watches[item["watch_id"]] for item in items if item["tier"] == args.tier and item["watch_id"] in watches], args.tier, None


def parse(argv):
    parser = argparse.ArgumentParser(description="全修好闸门：头、深、稳三连（经 scripts/fabric.sh run，FABRIC_DB 必须是 fabric_check）")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--tier", choices=TIERS, help="这一档的每个入口（清单里 off 档不在三连里）")
    which.add_argument("--watch", help="只做这个计划（M39-R5：新开一个入口前先过一次）")
    return parser.parse_args(argv)


def quiet_hold() -> dict | None:
    """禁读标记文件（recollect.QUIET_HOLD，M42、M43 在采的时候项目经理放着）在，就不许跑：闸门要读站点，不能和它们同时（7.0 第 13 条）。
    只认这个文件，不扫进程。"""
    if recollect.QUIET_HOLD.exists():
        return {"error": "quiet_hold", "file": str(recollect.QUIET_HOLD)}
    return None


def main(argv=None) -> int:
    held = quiet_hold()
    if held:  # 最先查：还没碰库、没导入业务模块、没发请求
        recollect.say(held)
        return 4
    if os.environ.get("FABRIC_DB") != "fabric_check":  # 只许隔离库；还没导入任何业务模块、没连库、没发请求
        recollect.say({"error": "FABRIC_DB_must_be_fabric_check"})
        return 2
    refusal = recollect.db_refusal(os.environ)
    if refusal:
        recollect.say(refusal)
        return 2
    args = parse(argv)
    entries, label, refused = select(args)
    if refused:
        recollect.say(refused)
        return 2
    from ops.preflight import check_watches

    bad = [row for row in check_watches() if not row["ok"]]
    if bad:  # 国内站点走了代理之类：不发请求
        for row in bad:
            recollect.say(row)
        recollect.say({"error": "preflight_failed", "bad": len(bad)})
        return 1
    os.environ["DATAFABRIC_FETCH_ENABLED"] = "true"  # 只在本进程：服务的环境不动
    tee = LogTee()
    tee.start()  # 从这里起的全部日志留一份（M39-R2）
    try:
        rows = []
        for watch in entries:
            rows.append(check_entry(watch))
            recollect.say(rows[-1])
            tee.line(rows[-1])
        summary = summarize(label, rows)
        saved = save(label, summary, rows)
        if saved is None:
            recollect.say({"error": "result_not_saved"})
        recollect.say(summary)
        tee.line(summary)
    finally:
        tee.finish(locals().get("saved"))
    return 0 if summary["ready"] else 1
    return 0 if summary["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
