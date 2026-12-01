"""网站和站点接口的采集插件 site_crawler（唯一采集框架的一部分）。

每个站点的知识只有一份：站点配置 fetch/sites/*（列表页、选择器、翻页、详情提取器、接口拉取函数）和
fetch/extractors/*。抓取、翻页、下载用 fetch/web_client.py、pagination.py、page_parser.py。
落库只有一种：写只追加的资料库版本，不写 documents 表、不把附件文字合并进父文档。
- 详情页 → web_capture 版本（原始 HTML + 提取结果 + 附件清单）；
- 接口记录、表格页的一张表 → site_record 版本（提取结果 + 接口原始字段）；
- 每个附件 → attachment 版本（链接、父记录、sha256、大小、类型、原件路径），正文由加工层
  clean.attachment_parse 按版本产出。附件下载失败只记在本次读取的 attachment_coverage 里。
附件记录身份是“父记录#attachment=附件链接”（attachment_record_id）。下载链接每次都不同的（ChiCTR 的链接带一次性令牌），
抽取器给附件一个固定的 key（页面上的字段名），身份改用“父记录#attachment=key”，带令牌的链接只在下载那一刻用，
不存进原件（否则每抓一次就多一个附件、多一个版本）。
一条记录读不到（拉取函数产出 ItemUnreadable：如 FiercePharma、Roche 的一篇详情页读了两次都不行；列表站点的一个详情页
读不出来也一样）：记在本次读取的 unread_items（网址 + 原因），不存版本，接着读下一条；读到底时运行标“部分完成”，
原因“有 N 条读不到”。连续 SITE_DOWN_AFTER 条都读不出来，不是某几页的问题，是站点出了故障：不再往下读，整次读取失败。
没存的下一轮从头读会再碰到：固定刷新里一个周期有条目读不到（连续几轮都读不到的死链除外），下一个周期不用“遇到已存的就停”，
从头整份读（fetch.source_refresh 的 read_all）。
列表一条都没解析到（列表页改版、接口改格式的样子）不算读完，标成失败（list_empty）；“解析到了但全是已存的”是正常读到旧的了。
增量读取（FetchRequest.known_stop）：每读完一条父记录（页面或接口记录）问一次 transport.Budget.known，已存且没变的父记录
不再下载它的附件（上一轮存过了）；连续够 known_stop 条就以 reached_known 停，不给续读位置。
分组读取（站点配置里 "by_group": True：港交所一家公司一组，NCCN 一份指南一组）：拉取函数在每一组开头给一个
GroupStart(第几组)，并从续读位置所在的那一组读起，不重放前面的组。续读位置多一个 "g"（第几组），"i" 是组内第几条。
“连续读到已存的就停”按组算：这一组读到旧的了，丢掉它剩下的条目，接着读下一组，一个周期读完全部的组。

读取方式（FetchRequest.query）：
- "by_url"，source_record_ids=详情页 URL：重抓这些页面及其附件；
- 站点配置里的某个 start_url：按翻页驱动列出详情页（表格页站点则逐张表），读 max_records 条，可续页；
- "records"（接口站点）：按站点的接口拉取函数逐条读，可续读；
- "stored_attachments"，source_record_ids=已存文档 URL：按 documents 库 attachments 表记录的链接
  重新下载附件原件（只读那张表，父页面不重抓）。
打开页面、下载附件、接口请求之前都等站点的限速（fetch.transport.wait / get；接口请求和附件下载的超时与 429 有界重试
也在 get 里）。读几条（max_records，页面和附件都算）、截止时间、“连续读到已存的就停”在这里的循环里数（transport.Budget）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from loguru import logger

from fetch import transport
from fetch.catalog import SITE_SOURCES, spec  # noqa: F401  SITE_SOURCES 供调用方使用
from fetch.extractors.text_tools import remove_extra_whitespace
from fetch.page_parser import route_webpage
from fetch.pagination import make_driver, same_site
from fetch.web_client import download_pdf, fetch_page
from fetch.windows import GROUP_LIMIT
from store.record_models import (
    ArchiveRecord,
    DupRow,
    EntrySkipped,
    FabricError,
    GroupInfo,
    GroupStart,
    ItemUnreadable,
    ReRead,
    make_uuid,
    source_time,
)

OPENFDA_PREFIX = "https://api.fda.gov/"  # 续读位置里的接口地址只许是这个站点的
WEB_SCHEMA = "datafabric.web_capture.v1"
RECORD_SCHEMA = "datafabric.site_record.v1"
ATT_SCHEMA = "datafabric.attachment.v1"
# v3 6.3：旧文档由 fetch.legacy_migration 重建给这个解析器用（旧爬虫存的页面或记录的 Markdown）；
# 不是我们自己的网页原件，也不是接口响应
LEGACY_SCHEMA = "datafabric.site.legacy_capture.v1"
HTML_INLINE_BYTES = 700 * 1024
LIST_EMPTY = "列表页一条都没解析到，可能改版"  # 列表里一条都没有：不是“没有新内容”（那是解析到了、但全是已存的）
SITE_DOWN_AFTER = 5  # 连续这么多条读不出来，就当站点出了故障，整次读取失败

from fetch.site_profiles import SITE_PROFILES  # noqa: E402  站点配置


def site_proxy(site):
    """这个站点的代理：站点配置里 proxy_env 写的环境变量（nccn 是 DATAFABRIC_PROXY_NCCN，如 http://127.0.0.1:7890）。
    设了，这个站点的页面渲染和附件下载都经它；站点没有 proxy_env 或变量没设，返回 None，直连。只管这一个站点，不设全局代理。"""
    name = SITE_PROFILES.get(site, {}).get("proxy_env")
    return (os.environ.get(name) or None) if name else None


def _store_root() -> Path:
    from settings import APP

    return Path(APP.RAW_DIR)


@lru_cache(maxsize=1)
def _documents_engine():
    from settings import APP
    from store.dsn_safe import safe_create_engine

    return safe_create_engine(APP.DB_URL, pool_pre_ping=True, connect_args={"options": "-c default_transaction_read_only=on"})


def _stored_attachment_links(site, parent_url):
    """documents 库 attachments 表里这个父文档的附件链接（只读、有界）。文档 uuid = uuid5(URL)。"""
    from sqlalchemy import text

    with _documents_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout='10s'"))
        rows = conn.execute(
            text(
                "SELECT a.file_url, a.file_name FROM attachments a JOIN documents d ON d.uuid=a.parent_uuid "
                "WHERE a.parent_uuid=:uuid AND d.source_site=:site AND NOT a.is_deleted AND a.file_url<>'' "
                "ORDER BY a.id LIMIT 50"
            ),
            {"uuid": make_uuid(parent_url), "site": site},
        ).all()
    return [{"url": r[0], "text": r[1] or ""} for r in rows]


@lru_cache(maxsize=1)
def _fabric_reader():
    from store.dsn_safe import safe_create_engine

    url = os.environ.get("DATAFABRIC_DATABASE_URL", "")
    return safe_create_engine(url, pool_size=1, max_overflow=1, pool_pre_ping=True) if url else None


def _article_record(site, key):
    """这篇文章（编号 key）在库里的记录号：最早存下它的那个页面地址（同时存过几个地址的，取最早的，再按地址排）。
    没存过、或没配资料库（单元测试）返回 None。只读、有界。"""
    engine = _fabric_reader()
    if engine is None:
        return None
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout='10s'"))
        return conn.execute(text(
            "SELECT source_record_id FROM fabric_versions WHERE source_id=:s AND source_record_id LIKE :p "
            "AND position('#' in source_record_id)=0 AND replaced_by IS NULL GROUP BY source_record_id "
            "ORDER BY min(first_seen_at), source_record_id LIMIT 1"), {"s": site, "p": "%/" + key + ".html"}).scalar()


def _earlier_in_cycle(site, record_id, fields, query, since, cursor) -> bool:
    """这一行（身份 record_id、各栏 fields）在这个周期的前面几段读到过吗（M39-R7）：库里这个身份的现行版本各栏和 fields 相同，
    而且这个版本是这个入口（query）从 since（周期开始）起、续读位置不是 cursor 的某一段（成功或部分完成的）读到的——
    运行的 version_ids 里记着这一段读到的全部版本，没变的也记。上一周期存的旧版本、同一段重试（续读位置相同）读到的不算。
    没配资料库（单元测试）是 False。只读、有界。"""
    engine = _fabric_reader()
    if engine is None:
        return False
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout='10s'"))
        return conn.execute(text(
            "SELECT 1 FROM fabric_versions v WHERE v.source_id = :s AND NOT v.is_demo AND v.source_record_id = :id "
            "AND v.replaced_by IS NULL AND v.payload->'facts'->'structured'->'fields' = CAST(:fields AS jsonb) "
            "AND EXISTS (SELECT 1 FROM fabric_runs r WHERE r.source_id = :s AND NOT r.is_demo AND r.kind = 'fetch' "
            "AND r.state IN ('completed', 'partial') AND r.request_payload->>'query' = :q AND r.created_at >= :since "
            "AND (r.request_payload->'continuation'->>'cursor') IS DISTINCT FROM CAST(:cursor AS text) "
            "AND r.version_ids @> jsonb_build_array(v.version_id)) LIMIT 1"),
            {"s": site, "id": record_id, "fields": json.dumps(fields, ensure_ascii=False), "q": query, "since": since,
             "cursor": cursor}).first() is not None


def _duplicate_article(site, url, key, seen):
    """一篇一条记录（审计 F4）：同一篇文章（编号相同）挂在几个栏目、几个地址下，记录号是最早存下它的那个地址，
    别的地址都跳过（存量里已经两个地址各存一份的，也只再读最早的那个）。这次读取里已经见过这个编号也跳过。"""
    if key in seen:
        return True
    seen.add(key)
    canonical = _article_record(site, key)
    return canonical is not None and canonical != url


def attachment_record_id(parent_id: str, url: str) -> str:
    """附件记录身份 = 父页面 + 附件链接。同一文件挂在两个页面下（NMPA 同一公告在两个栏目各有地址）是两条
    稳定记录，不会来回换版本；同一份文件的原件按 sha256 只存一份，解析结果也按 sha256 复用。"""
    rid = parent_id + "#attachment=" + url
    if len(rid) > 400:
        rid = parent_id + "#attachment-sha256=" + hashlib.sha256(url.encode()).hexdigest()
    return rid


def _links(parsed):
    """解析结果里的附件链接，整理成 {"url", "text"}：提取器把名称叫 "name"，已存附件表叫 "text"。每次访问都不同的链接
    （ChiCTR 的带一次性令牌）还有一个 "key"，是这个附件固定的名字（页面上的字段名）：见 _name。"""
    links = []
    for link in parsed.get("attachment_links") or []:
        if link and link.get("url"):
            links.append({"url": link["url"], "text": link.get("text") or link.get("name") or "",
                          **({"key": link["key"]} if link.get("key") else {})})
    return links


def _name(link):
    """附件在父项下的名字：它的链接；链接每次访问都变的，用它的 key。"""
    return link.get("key") or link["url"]


def _kept_url(link):
    """原件里保留的链接。带 key 的链接只用来下载，不保留：它的令牌会让同一个页面每读一次都像是新版本。"""
    return "" if link.get("key") else link["url"]


def _listed(parent_id, link):
    """父项的原件里怎样列出一个附件链接。"""
    return {"record_id": attachment_record_id(parent_id, _name(link)), "url": _kept_url(link),
            "text": link.get("text", "")}


def _sha256_file(path: str) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _on_site(site, url) -> bool:
    """url 的主机是站点主机（站点配置里 url_pattern 的主机部分，如 "fda.gov/news-events/..." 取 "fda.gov"）或它的子域。"""
    return same_site(SITE_PROFILES[site].get("url_pattern"), url)


def _record(record_id, data) -> ArchiveRecord:
    return ArchiveRecord(
        source_record_id=record_id,
        record_kind="document",
        raw_content=json.dumps(data, ensure_ascii=False, sort_keys=True),
    )


STOP_AT_ONCE = frozenset({"cninfo"})  # 附件回了网页、或被拒绝（403、412）就立即停这个入口，不等连续三次（M50-R7、G11）
ATTACHMENT_REFUSED_AFTER = 3  # 同一次读取里，同一个站的附件连续这么多次被站点拒绝（403、412），就停这个入口并报（M44）


def _refused_code(exc) -> str | None:
    """附件下载抛的错是不是站点拒绝：HTTP 403 或 412 返回状态码，其他返回 None。"""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (403, 412):
        return str(exc.response.status_code)
    return None


class _Resume(transport.Stop):
    """预算在某一父项的附件中途用完：attachment 是下一个要读的附件序号；page_recorded 表示这一页的
    页面版本已经保存，续读时只为拿附件链接和会话重取页面，不再占版本名额（否则 max_records=1
    时每轮都被父页面占满，永远读不到附件）。"""

    def __init__(self, reason, attachment, page_recorded=False):
        super().__init__(reason)
        self.attachment = attachment
        self.page_recorded = page_recorded


class _Reader:
    """一次读取：版本、附件覆盖和续读位置。额度是 transport.Budget——版本数 ≤ max_records（父页面和附件都算）、
    截止时间，每存一条、每下一个附件之前查；单个附件 ≤ DATAFABRIC_ATTACHMENT_MAX_BYTES。
    任何一项用完就停：已读到的保留，stop_reason 写明是哪一项，给续读位置，不声称读到底。"""

    def __init__(self, request):
        self.request = request
        self.budget = transport.Budget(request)
        self.site = request.source_id
        self.profile = SITE_PROFILES[self.site]
        self.spec = spec(self.site)
        self.records: list[ArchiveRecord | None] = []
        # 本次读取的附件覆盖情况（stored / download_failed / too_large / not_a_file / not_attempted ...）。放在读取结果里，
        # 不放进页面原件：原件只放来源给出的内容，否则同一页面每重试一次就因状态不同多一个版本。
        self.coverage: list[dict] = []
        # 本次读取里读不到的条目（网址 + 原因），同样只记在读取结果里，不存版本
        self.unread: list[dict] = []
        self.unread_in_a_row = 0  # 连续读不到的条数；读到一条就清零
        self.refused_in_a_row = 0  # 连续被站点拒绝（403、412）的附件数；下到一个或别的错就清零（M44）
        # 列表里指向别的网站的条目（NMPA 栏目里转链到药审中心、医保局、市场监管总局的文件）：不读不存，记在读取结果里。
        # 用本站的提取器读别站页面读不出正文，以前存下来的是通用兜底抽出的整页文字
        self.skipped: list[dict] = []
        self.position = 0  # 读到第几个父项了（分组读取：这一组里第几条）；停下时的续读位置指向它
        self.group = 0  # 分组读取：读到第几组了；不分组的站点一直是 0
        self.group_info: dict[int, dict] = {}  # 分组读取：每组（公司）站上多少条（GroupInfo）；同一组续读时再报一次，取后一次
        self.driver = None  # 翻页驱动；它报的站上总行数（分页控件上的“共 N 条”、列表数据报的 total）写进读取结果（source_total）
        # 列表网页站点：这一段在列表上走过的条数（含被跳过的外链、非本栏、重复文章），写进读取结果（rows_listed）；其他读法是 None
        self.rows_listed = None
        # 续读位置里的列表页位置：下一个没读完的条目在列表第几页（从 0 数）、页内第几条；翻页驱动不报页号的站点是 None（老格式）
        self.list_page, self.row, self.page_url = None, 0, None
        self.walk_page, self.walk_row = None, 0  # 列表遍历到哪一页、这一页走到第几条（页变了就从 0 重数）
        # 接口站点（openFDA）：正在读的那一页的接口地址和页内第几条；拉取函数把当前页地址写进 api_progress["url"]
        self.api_url, self.api_row, self.api_progress = None, 0, {}
        self.resume = {"page": None, "row": 0, "pu": None, "nx": None, "anchor": None}  # 续读位置里新格式的几项（老格式都是 None）
        self.started = False  # 这一段读到第一个条目了吗（还没读到，续读位置原样不动）
        # 锚：最后读完的那一条的网址、它在列表第几页（从 0 数）、这一页已读完几条、这一页的网址（只有按“下一页”链接翻页的站点有）
        self.anchor_url, self.anchor_page, self.anchor_row, self.anchor_pu = None, None, 0, None
        self.anchor_lost = False  # 续读时记下的锚在记下的那一页和前一页都找不到（回执 resume_anchor_lost）
        self.listed_any = False  # 列表上有没有出现过条目（一条都没有是 list_empty）
        self.seen_base = 0  # 这一段交出的第一行在整个列表里的序号
        self.articles, self.article_key = set(), self.profile.get("article_key")  # 一篇一条记录：这一段见过的文章编号
        # 没有文章编号的站点：这一段见过的列表条目网址 → 第一次出现在列表第几页（从 0 数）。再出现：同一页里是站上真列了两遍
        # （duplicate_article，跳过）；跨页是翻页重叠或列表中途动了（pager_overlap，不算跳过，不平账，记进 overlaps；M39-R9、R12）
        self.urls, self.overlaps = {}, []
        self.fill_known = 0  # --fill 补漏：库里已有这个入口的现行记录、不读正文只记数的行数（M39-R12）
        # 列表数据直读：列表中途动了、翻页多读一遍的行（移动重读，M39-R7）。moved_left：这一段开头还有几行可以算跨段的移动重读
        # （续读位置里记的上一段最后一次取页的总数 tot 和这一段第一次取页的总数比，加上上一段没用完的 mv）；None 是这一段还没读到任何一行。
        # rr_left：一段之内认出的那一块里还剩几行（读取方读到 ReRead 记下），都记进续读位置，下一段接着算
        self.moved_left, self.rr_left = None, 0

    def add(self, record, at=None, downloaded=False):
        """一个版本占一个名额（at：填回先占的位置；downloaded：下完了的附件，到点也存完再停，M39-R10）。"""
        if at is None:
            self.budget.take_record(downloaded)
            self.records.append(record)
        else:
            self.records[at] = record

    def skip(self, unread):
        """拉取函数读不到一条记录（ItemUnreadable）：记下网址和原因，不存版本，读取接着往下走。"""
        self.budget.check()  # 这期间时间用完了：那是停在这一条（续读从这里接），不是这一条读不到
        self.budget.known(None)  # 没存的不算“已存”：连续数清零，“遇到已存的就停”跳不过它
        self.unread.append({"url": unread.url, "reason": unread.reason,
                            **({"group": unread.group} if getattr(unread, "group", None) else {})})
        logger.warning("站点 {} 有一条读不到：{} | {}", self.site, unread.reason, unread.url)
        self.unread_in_a_row += 1
        if self.unread_in_a_row >= SITE_DOWN_AFTER:
            raise FabricError("site_down", f"连续 {SITE_DOWN_AFTER} 条读不出来，站点可能出了故障；最近一条 {unread.url}：{unread.reason}")

    def note_group(self, info) -> None:
        """分组读取：这一组（一家公司）站上有几条、其中几条跳过（GroupInfo）。同一组续读时再报一次，取后一次。"""
        self.group_info[info.index] = {"key": info.key, "name": info.name, "site_total": info.site_total,
                                       "skipped": info.skipped, **({"extra": info.extra} if info.extra else {})}

    def note_dup(self, ident) -> None:
        """列表数据直读：读到了站上自己重复的一行，记 1 行重复（计数和受理号记在翻页驱动的 dup_rows、dup_ids 上，进回执）。
        只在读取方真读到这一行时记：续读位置以前的行（上一段读过的）丢掉了，不走到这里。"""
        self.driver.dup_rows += 1
        self.driver.dup_ids.append(ident)

    def note_reread(self, parsed) -> None:
        """列表数据直读：读到了一行移动重读（驱动在一段之内认出的 ReRead）：记进 reread_rows，不算重复行；这一块里还剩几行记下来。"""
        self.driver.reread_rows += 1
        self.rr_left = parsed.left

    def _json_list_cycle(self):
        """列表数据直读站点、又有周期开始的时间：返回这一周期开始的时间；不是、或没有（ops/read_leg.py 读一段）是 None，不查库。"""
        since = self.request.cycle_started_at
        if since is None or self.driver is None or self.profile.get("source_type") != "json_list":
            return None
        return since

    def moved_start(self) -> None:
        """这一段读到第一行时调一次：开头有几行可以算跨段的移动重读（M39-R7）。站上总数在上一段最后一次取页（续读位置里的 tot）和这一段
        第一次取页之间多了 k（k 大于 0），续读位置以后的 k 行是刚读过的；加上上一段没用完的（mv）。总数没变或变少的是 0。"""
        if self.moved_left is not None:
            return
        tot, carry = _cursor_moved(self.request)
        start = getattr(self.driver, "start_total", None)
        self.moved_left = carry + (start - tot if tot is not None and start is not None and start > tot else 0)

    def reread_in_cycle(self, parsed) -> bool:
        """这一行是不是跨段的移动重读（M39-R7）：开头的 moved_left 行内，这一行在这个周期的前面几段已经读到过（同一身份、各栏相同，
        库里查，和 dup_in_cycle 同一个 _earlier_in_cycle）就是；记进 reread_rows，不算重复行，不再存，名额减 1。第一条不是的，后面就都不算了。"""
        since = self._json_list_cycle()
        if since is None:
            self.moved_left = 0
            return False
        if self.moved_left <= 0:
            return False
        fields = (parsed.get("structured_data") or {}).get("fields")
        cursor = self.request.continuation.cursor if self.request.continuation else None
        if fields and _earlier_in_cycle(self.site, parsed["uuid"], fields, self.request.query, since, cursor):
            self.moved_left -= 1
            self.driver.reread_rows += 1
            return True
        self.moved_left = 0
        return False

    def dup_in_cycle(self, parsed) -> bool:
        """列表数据直读的站点（json_list）：这一行在这个周期的前面几段已经读到过（同一身份、各栏相同）——站上自己重复的行，
        孪生的两行被续读切在两段里的那一种。记 1 行重复，这一行不再存。周期开始的时间在请求里（cycle_started_at，调度填）；
        没有（ops/read_leg.py 读一段）不认。"""
        since = self.request.cycle_started_at
        if since is None or self.driver is None or self.profile.get("source_type") != "json_list":
            return False
        fields = (parsed.get("structured_data") or {}).get("fields")
        cursor = self.request.continuation.cursor if self.request.continuation else None
        if not fields or not _earlier_in_cycle(self.site, parsed["uuid"], fields, self.request.query, since, cursor):
            return False
        self.note_dup(fields.get("受理号") or parsed["uuid"])
        return True

    def gate(self, next_url):
        """接口站点要去取下一页之前（拉取函数调）：下一页的地址记成续读位置；额度用完或到点就在这里停，不去发这个请求。"""
        self.api_url, self.api_row = next_url, 0
        self.budget.need_record()

    def _refused_limit(self) -> int:
        """同一个站的附件连续被拒绝几次就停这个入口：默认三次；STOP_AT_ONCE 里的站（巨潮）一次就停。"""
        return 1 if self.site in STOP_AT_ONCE else ATTACHMENT_REFUSED_AFTER

    def _stop_on_web_page(self, status, entry) -> None:
        """附件地址回的是网页：STOP_AT_ONCE 里的站（巨潮，疑似验证页）立即停，别的站记缺口、接着读。"""
        if status == "not_a_file" and self.site in STOP_AT_ONCE:
            raise FabricError("site_refused", f"{self.site} 的附件地址回的不是文件而是网页，疑似验证页；{entry['url']}")

    def attachment(self, link, parent_id, cookies, discovered, parent=None):
        """下载一个附件；返回父页面附件清单里的一项，成功时同时加一条附件版本。额度用完抛 transport.Stop。
        parent：所属页面的标题、发布日期、文号（_parent_context），写进附件原件：附件记录继承所属公告的日期，
        进知识库时开头写所属公告的标题和文号。"""
        url = (link or {}).get("url") or ""
        key = (link or {}).get("key") or ""
        record_id = attachment_record_id(parent_id, _name(link))
        entry = {"record_id": record_id, "url": _kept_url(link), "text": (link or {}).get("text", ""),
                 "status": "stored"}
        self.budget.need_record()
        try:
            # 带 key 的链接（每次都不同）：原件落盘的路径也用附件记录号，同一个文件每次落在同一处
            info = download_pdf(url, parent_uuid=parent_id, source_site=self.site, cookies=cookies,
                                store_as=record_id if key else "", proxy=site_proxy(self.site))
            sha, size = _sha256_file(info["local_path"])
        except ValueError as exc:
            status = {"response_too_large": "too_large", "html_page_not_a_file": "not_a_file"}.get(
                str(exc), "download_failed")
            self._stop_on_web_page(status, entry)
            self.refused_in_a_row = 0
            entry.update(status=status, error=str(exc)[:80])
            self.coverage.append({"parent_record_id": parent_id, **entry})
            return entry
        except Exception as exc:  # noqa: BLE001 -- 附件失败是覆盖缺口，不让父页面失败
            code = _refused_code(exc)
            self.refused_in_a_row = self.refused_in_a_row + 1 if code else 0
            entry.update(status="download_failed", error=f"site_refused_{code}" if code else type(exc).__name__)
            self.coverage.append({"parent_record_id": parent_id, **entry})
            if self.refused_in_a_row >= self._refused_limit():  # 单个被拒可能是死链；连着三次就是对方不让下：停这个入口（M44）
                raise FabricError("site_refused", f"{self.site} 的附件连续 {self.refused_in_a_row} 次被站点拒绝（HTTP {code}）；最近一个 {entry['url']}") from None
            return entry
        self.refused_in_a_row = 0
        entry.update(sha256=sha, size=size)
        # 文件名：页面上的文字；没有就用网址末段。带 key 的链接网址里没有文件名，用站点在响应头里给的名字
        name = entry["text"] or (key and info.get("file_name")) or key or Path(urlparse(url).path).name
        self.add(
            _record(
                record_id,
                {
                    "schema_version": ATT_SCHEMA,
                    "role": "attachment",
                    "site": self.site,
                    "url": entry["url"],
                    **({"key": key} if key else {}),
                    "parent_record_id": parent_id,
                    "file_name": name,
                    "file_ext": (info.get("file_ext") or "").lower(),
                    "sha256": sha,
                    "size": size,
                    "store_path": info["local_path"],
                    "discovered_from": discovered,
                    "status": "stored",
                    **({"parent": parent} if parent else {}),
                },
            ),
            downloaded=True,  # 下完了的存完再停，哪怕这时到点了（M39-R10 第 4 条）
        )
        self.coverage.append({"parent_record_id": parent_id, **entry})
        return entry

    def attachments(self, links, parent_id, cookies, discovered, skip, parent=None, retry=False):
        """下载一个父项的附件（前 skip 个上一轮读过了，跳过）。预算在中途用完：后面的记成 not_attempted，
        抛 _Resume，续读位置指向下一个要读的附件。
        retry：这一段是从这个父项的附件接着读的（页面版本上一段已存，续读位置停在 skip 这个附件上）。这一段第一个要下的附件
        是上一段中途没下完的那个，这一次整段时间都归它：到截止还没完成，记成附件缺口（attachment_timeout，M39-R10），续读位置越过它，
        后面的照常往下走（时间已用完，下一个会立刻停，续读位置从下一个附件起）。一个附件在一个周期里最多下两次。"""
        for position, link in enumerate(links):
            if position < skip:
                continue
            sent = transport.SENT["bytes"]
            try:
                self.attachment(link, parent_id, cookies, discovered, parent)
            except transport.Stop as stop:
                if retry and position == skip and stop.reason == "deadline":
                    self.coverage.append({"parent_record_id": parent_id, "url": _kept_url(link), "text": (link or {}).get("text", ""),
                                          "status": "attachment_timeout", "bytes": transport.SENT["bytes"] - sent,
                                          "record_id": attachment_record_id(parent_id, _name(link))})
                    logger.warning("附件到点没下完，记成缺口（attachment_timeout）：{}，已下 {} 字节", _kept_url(link), transport.SENT["bytes"] - sent)
                    continue
                for later in links[position:]:
                    self.coverage.append({"parent_record_id": parent_id, "url": _kept_url(later),
                                          "status": "not_attempted",
                                          "record_id": attachment_record_id(parent_id, _name(later))})
                raise _Resume(stop.reason, position, page_recorded=True) from None

    def site_record(self, parsed, raw, skip_attachments=0, record_page=True):
        """接口记录或表格页的一张表 → 一条 site_record 版本；结果里列出的附件和详情页一样各成版本。
        记录身份是站点给的稳定编号（接口：uuid5(站点:记录键)，与 documents 库的文档 uuid 同一算法）。"""
        record_id = parsed.get("uuid") or ""
        if not record_id:
            raise FabricError("native_id_missing", "站点记录缺少稳定编号")
        if record_page:
            self.budget.need_record()
        links = _links(parsed)
        if record_page:
            record = _record(record_id, {
                "schema_version": RECORD_SCHEMA,
                "role": "site_record",
                "site": self.site,
                "url": parsed.get("source_url") or "",
                "record_id": record_id,
                "parsed": {k: parsed.get(k) for k in (
                    "title", "publish_date", "markdown", "parse_method", "structured_data", "extra")},
                # 接口原始字段；拉取函数已直接给出解析结果的站点没有原始字段（如实为空）
                "raw": raw,
                "attachments": [_listed(record_id, link) for link in links],
            })
            self.add(record)
            self.unread_in_a_row = 0
            if self.budget.known(record):  # 增量读取：已存且没变，附件也是上一轮存的，不再下载
                return
        self.attachments(links, record_id, None, "site_record", skip_attachments,
                         _parent_context(self.profile, parsed), retry=not record_page)

    def open_page(self, url):
        """打开一个详情页并解析：取页面、解析、多页文章拼上子页、站点对整篇正文的收尾。返回（页面, 解析结果, 子页原件）。
        不存版本、不占名额；page() 和 ops/spot_check.py（M43-R4，只读核对）共用这一份。"""
        cfg = self.profile
        page_data = fetch_page(
            url,
            wait_selector=cfg.get("detail_wait_selector"),
            disable_resources=cfg.get("disable_resources", True),
            solve_cloudflare=cfg.get("solve_cloudflare", False),
            use_simple_fetch=cfg.get("use_simple_fetch", False),
        )
        parsed = route_webpage(page_data, site_key=self.site)
        subpages = self.continuation(url, page_data["page"], parsed)
        if cfg.get("markdown_finish") and parsed.get("markdown"):  # 站点对整篇正文的收尾（NMPA：小标题统一定级）
            parsed["markdown"] = cfg["markdown_finish"](parsed["markdown"])
        return page_data, parsed, subpages

    def page(self, url, skip_attachments=0, record_page=True):
        """读一个详情页和它的附件。skip_attachments：续读时这一页前面已读过的附件数；record_page=False：
        这一页的页面版本上一轮已保存，这次只为拿附件链接和会话重取，不再占版本名额。
        预算在附件中途用完时，父页面照常保存，抛 _Resume（续读位置指向下一个附件）。"""
        cfg = self.profile
        if record_page:
            self.budget.need_record()
        page_data, parsed, subpages = self.open_page(url)
        html = getattr(page_data["page"], "html_content", "") or ""
        raw = html.encode("utf-8")
        html_sha = hashlib.sha256(raw).hexdigest()
        capture = {
            "schema_version": WEB_SCHEMA,
            "role": "web_capture",
            "site": self.site,
            "url": url,
            "parsed": {k: parsed.get(k) for k in ("title", "publish_date", "markdown", "parse_method", "extra")},
            "attachments": [],
        }
        if len(raw) <= HTML_INLINE_BYTES:
            capture["html"] = html
        else:
            path = _store_root() / self.site / "html" / (html_sha + ".html")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(raw)
            capture["html_store_path"] = str(path)
        if subpages:
            capture["continuation_pages"] = subpages
        index = len(self.records)
        if record_page:
            self.add(None)  # 占位：父页面排在它的附件前面
        cookies = page_data.get("cookies") or []
        links = _links(parsed)
        # 原件里的附件清单只有来源给出的链接和文字；每个附件这次读没读到记在 coverage
        capture["attachments"] = [_listed(url, link) for link in links]
        if record_page:
            record = _record(url, capture)
            self.add(record, at=index)
            self.unread_in_a_row = 0
            if self.budget.known(record):  # 增量读取：已存且没变，附件也是上一轮存的，不再下载
                return
        self.attachments(links, url, cookies, "detail_page", skip_attachments, _parent_context(cfg, parsed),
                         retry=not record_page)

    def continuation(self, url, page, parsed):
        """多页文章（站点配置有 continuation_links / continuation_extractor，如 NMPA“共3页”）：逐页抓子页，
        正文接在第 1 页后面（空一行），子页上的附件并进附件清单；返回各子页的原件 [{url, html 或 html_store_path}]，
        存进第 1 页的原件。子页读不出来，整篇算读不到（抛出），不存只有第 1 页的半篇。"""
        extract, find = self.profile.get("continuation_extractor"), self.profile.get("continuation_links")
        hrefs = find(page) if extract and find else []
        if not hrefs:
            return []
        cfg, pages = self.profile, []
        known = {link.get("url") for link in parsed.get("attachment_links") or []}
        for href in hrefs:
            sub_url = urljoin(url, href)
            if not _on_site(self.site, sub_url):
                continue
            sub = fetch_page(sub_url, wait_selector=cfg.get("detail_wait_selector"),
                             disable_resources=cfg.get("disable_resources", True),
                             solve_cloudflare=cfg.get("solve_cloudflare", False),
                             use_simple_fetch=cfg.get("use_simple_fetch", False))
            got = extract(sub["page"])
            body = remove_extra_whitespace(got.get("body_text") or "")
            if body:
                parsed["markdown"] = ((parsed.get("markdown") or "# " + (parsed.get("title") or "")) + "\n\n" + body)
            for link in got.get("attachment_links") or []:
                if link.get("url") not in known:
                    known.add(link.get("url"))
                    parsed.setdefault("attachment_links", []).append(link)
            raw = (getattr(sub["page"], "html_content", "") or "").encode("utf-8")
            entry = {"url": sub_url}
            if len(raw) <= HTML_INLINE_BYTES:
                entry["html"] = raw.decode("utf-8")
            else:
                path = _store_root() / self.site / "html" / (hashlib.sha256(raw).hexdigest() + ".html")
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_bytes(raw)
                entry["html_store_path"] = str(path)
            pages.append(entry)
        if pages:
            parsed["extra"] = {**(parsed.get("extra") or {}), "page_count": 1 + len(pages)}
        return pages


def _parent_context(profile, parsed):
    """附件继承的所属页面信息（站点配置 attachments_inherit_parent 打开的站点）：标题、发布日期、文号。"""
    if not profile.get("attachments_inherit_parent"):
        return None
    extra = parsed.get("extra") or {}
    context = {"title": parsed.get("title") or "", "publish_date": parsed.get("publish_date") or "",
               "doc_number": extra.get("doc_number") or "", "about": extra.get("attachment_about") or [],
               "label": profile.get("attachment_parent_label") or ""}
    return {k: v for k, v in context.items() if v} or None


def _site_results(reader, query, resume_at=0):
    """接口站点（query="records"）逐条给出（解析结果, 接口原始字段）；表格页站点（query=start_url）逐张表给出
    （解析结果, None）。续读时从头重放到续读位置（拉取函数没有可恢复的游标）。"""
    profile = reader.profile
    if profile.get("source_type") == "api":
        if query != "records":
            raise FabricError("unknown_query", "接口站点只支持 query=records")
        from fetch.api_fields import to_result

        fetch = profile["api_fetcher"]
        # proxy：拉取函数自己开浏览器时用它（nccn）；daily：这一段是增量读取（日常），分页、分份的拉取函数每家只读最新的几份
        api = {**profile.get("api", {}), "proxy": site_proxy(reader.site), "daily": bool(reader.request.known_stop)}
        # 续读时前 resume_at 条是重放、读取方会丢掉：拉取函数可以只给占位、不读详情页（roche）
        api["resume_at"] = 0 if profile.get("by_group") else resume_at  # 分组读取不重放
        # 分组读取：续读位置所在那一组里，前 resume_at 条上一段读过了、读取方会丢掉。拉取函数可以直接跳到那一页，前面的行只给 None
        # 占位（占一个位置、不出记录），不用把这一家从第 1 页重翻一遍（巨潮，M50）
        api["group_resume_at"] = resume_at if profile.get("by_group") else 0
        if profile.get("api_resume") == "link":  # 接口响应头 Link 给下一页的地址：续读直接取记下的那一页（fetch.extractors.fda）
            api.update(resume_url=reader.resume.get("nx"), progress=reader.api_progress, gate=reader.gate)
        for raw in fetch(api, reader.group) if profile.get("by_group") else fetch(api):
            if raw is None:  # 占位：这一行上一段读过了，拉取函数没有再去取；只占一个位置
                yield None, None
                continue
            if isinstance(raw, GroupInfo):  # 这一组站上有几条：记进回执，不出记录、不占位置
                reader.note_group(raw)
                continue
            if isinstance(raw, ItemUnreadable | GroupStart):  # 读不到这一条、接着往下读了 / 新的一组：原样传下去
                yield raw, None
                continue
            parsed, kept = to_result(reader.site, profile, raw)
            yield parsed, kept
        return
    if query not in profile.get("start_urls", []):
        raise FabricError("unknown_start_url", "列表入口不在该站点配置的 start_urls 里")
    driver = reader.driver = make_driver(reader.site, profile, query)
    # 列表数据直读的站点续读时直接跳到续读位置所在的页，前面的行只给占位（下面按位置丢掉）
    table_data = driver.iter_table_data(resume_at) if profile.get("source_type") == "json_list" else \
        driver.iter_table_data()
    with closing(table_data) as pages:  # 读满不再要，浏览器就收工
        for batch in pages:
            for parsed in batch:
                yield parsed, None


def _cursor(request):
    """续读位置 → (第几个父项, 第几个附件, 页面版本是否已保存, 第几组)。"""
    if not request.continuation:
        return 0, 0, False, 0
    try:
        value = json.loads(request.continuation.cursor)
        return int(value["i"]), int(value["a"]), bool(value.get("p")), int(value.get("g", 0))
    except (ValueError, KeyError, TypeError):
        raise FabricError("invalid_cursor", "续读位置无效") from None


def _cursor_extra(request) -> dict:
    """续读位置里新格式的几项：page（列表第几页，从 0 数）、row（页内第几条）、pu（这一页的网址，只有按“下一页”链接翻页的
    站点记）、nx（接口站点这一页的接口地址，只许 api.fda.gov）。老格式（只有 i、a、p）这几项都是 None。"""
    extra = {"page": None, "row": 0, "pu": None, "nx": None, "anchor": None}
    if not request.continuation:
        return extra
    try:
        value = json.loads(request.continuation.cursor)
        for key in ("page", "row"):
            if key in value:
                extra[key] = int(value[key])
                if extra[key] < 0:
                    raise ValueError(key)
        extra["page"] = extra["page"] if "page" in value else None
        for key, ok in (("pu", lambda text: text.startswith("https://")), ("nx", lambda text: text.startswith(OPENFDA_PREFIX)),
                        ("anchor", lambda text: 0 < len(text) <= 2000)):
            if value.get(key) is not None:
                if not (isinstance(value[key], str) and ok(value[key])):
                    raise ValueError(key)
                extra[key] = value[key]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise FabricError("invalid_cursor", "续读位置无效") from None
    return extra


def _cursor_moved(request) -> tuple[int | None, int]:
    """续读位置里列表数据直读的两项（M39-R7）：tot 是上一段最后一次取页时站上的总数，mv 是上一段没用完的移动重读名额；没有（老格式、
    第一段）是 (None, 0)。"""
    if not request.continuation:
        return None, 0
    try:
        value = json.loads(request.continuation.cursor)
        out = []
        for key in ("tot", "mv"):
            number = value.get(key)
            if number is not None and (isinstance(number, bool) or not isinstance(number, int) or number < 0):
                raise ValueError(key)
            out.append(number)
    except (ValueError, TypeError, AttributeError):
        raise FabricError("invalid_cursor", "续读位置无效") from None
    return out[0], out[1] or 0


def _moved_position(reader) -> dict:
    """续读位置里列表数据直读的两项（M39-R7）：tot＝这一段最后一次取页时站上的总数，mv＝移动重读还没用完的名额（跨段的没用完的加上
    一段之内认出的那一块里还剩的）。这一段一行都没读到的，原样带上一段的（总数的变化要留给下一段比）。"""
    tot, carry = _cursor_moved(reader.request)
    if reader.moved_left is not None:  # 这一段读到过行
        last = getattr(reader.driver, "last_total", None)
        tot, carry = (tot if last is None else last), reader.moved_left + reader.rr_left
    return {**({"tot": tot} if tot is not None else {}), **({"mv": carry} if carry else {})}


def _read_named(request, reader, start):
    """query=by_url / stored_attachments：父项就是请求里的记录号，按顺序读。"""
    start_i, start_a, start_recorded = start[:3]
    for url in request.source_record_ids:
        if not _on_site(reader.site, url):
            raise FabricError("url_outside_site", "链接不属于该来源站点")
    for position in range(start_i, len(request.source_record_ids)):
        reader.position = position
        url = request.source_record_ids[position]
        skip = start_a if position == start_i else 0
        if request.query == "by_url":
            reader.page(url, skip_attachments=skip,
                        record_page=not (position == start_i and start_recorded))
            continue
        for k, link in enumerate(_stored_attachment_links(reader.site, url)):
            if k < skip:
                continue
            try:
                reader.attachment(link, url, None, "stored_attachments_table")
            except transport.Stop as stop_here:
                raise _Resume(stop_here.reason, k, page_recorded=False) from None


def _read_site_records(request, reader, start):
    """接口站点和表格页站点：父项是站点给出的各条结果，续读时从头重放。分组读取的站点（by_group）不重放：拉取函数从续读位置
    所在的那一组读起，组内前 start_i 条上一段读过了，丢掉；这一组读到旧的了（或读够 GROUP_LIMIT 条）就丢掉它剩下的，到下一组。
    接口站点（openFDA）的续读位置记着这一页的接口地址：直接取这一页，页首读起，不重放前面的页。"""
    start_i, start_a, start_recorded, group = start
    by_group = reader.profile.get("by_group")
    position, skipping, yielded = -1, False, False  # position：这一组（不分组的站点是整个结果）里第几条
    nx, base = reader.resume.get("nx"), 0
    if nx:
        reader.api_url, reader.api_row = nx, 0  # 页内行数从页首数起
        base, start_i = max(start_i - reader.resume["row"], 0), reader.resume["row"]  # 接口分页页内顺序确定：跳过本页已读完的前 row 条
    with closing(_site_results(reader, request.query, start_i)) as results:
        for parsed, raw in results:
            if isinstance(parsed, GroupStart):
                reader.group, position, skipping = parsed.index, -1, False
                _group_begins(reader, parsed, group, start_i)
                continue

            yielded, position = yielded or parsed is not None, position + 1  # None：认不出身份的一行，只占一个位置
            page_row = _api_row(reader)
            if skipping or (reader.group == group and position < start_i):
                reader.api_row += 1
                continue  # 丢掉的：这一组已经够了；或前面的是重放：续读位置只往前走，重放途中停下也不倒退
            reader.position, reader.started = base + position, True
            first = (page_row == (nx, reader.resume["row"])) if nx else (reader.group == group and position == start_i)
            skipping = _one_record(reader, parsed, raw, (start_a if first else 0, not (first and start_recorded)), by_group)
            # 拉取函数在循环来要下一条时才去读它：停在那里，就从那一条接着读
            reader.position = base + position + 1
            reader.api_row += 1
            skipping = skipping or bool(by_group and request.known_stop and position + 1 >= GROUP_LIMIT)
    if not (yielded or start_i or group or nx) and getattr(reader.driver, "total", None) != 0:
        # 一条都没解析到，站上又没有报 0：列表页改版、接口改格式的样子，失败。站上自己报了 0 行（空页签、"暂无内容"）是读到底、0 行（M37-R1）
        raise FabricError("list_empty", LIST_EMPTY)


def _group_begins(reader, parsed, group, start_i):
    """分组读取：新的一组开始了。"""
    reader.position = start_i if parsed.index == group else 0
    reader.budget.known_run = 0  # “连续几条已存”按组数
    reader.budget.check()  # 到点了就停在这一组的开头，续读从这一组读起


def _one_record(reader, parsed, raw, attachments, by_group) -> bool:
    """存一条接口记录或表格行（读不到的记下来）。返回这一组是不是读到旧的了（分组读取才有）。
    attachments：(前几个附件上一段读过了, 这一条的版本要不要占名额)。"""
    skip_attachments, record_page = attachments
    try:
        if hasattr(reader.driver, "reread_rows"):  # 列表数据直读：这一段读到第一行时，算开头有几行可以是跨段的移动重读
            reader.moved_start()
        if parsed is None:  # 列表数据直读：认不出身份的行不出记录，只占一个位置（续读位置按真实行序数）
            return False
        if isinstance(parsed, DupRow):  # 站上重复的行（一段之内认出的）：读到这一行才记 1 行重复，不出记录
            reader.note_dup(parsed.id)
            return False
        if isinstance(parsed, ReRead):  # 列表中途动了、翻页多读的一遍（一段之内认出的）：记 reread_rows，不算重复行，不出记录
            reader.note_reread(parsed)
            return False
        reader.rr_left = 0
        if isinstance(parsed, ItemUnreadable):  # 读不到：不存版本，记下，接着读下一条
            reader.skip(parsed)
        elif reader.reread_in_cycle(parsed):  # 跨段的移动重读：不算重复行，不再存（M39-R7）
            return False
        elif reader.dup_in_cycle(parsed):  # 周期里前面几段读到过这一行：站上重复的行，记 1 行重复，不再存（M39-R7）
            return False
        else:
            reader.site_record(parsed, raw, skip_attachments=skip_attachments, record_page=record_page)
    except transport.Stop as stop:
        if not (by_group and stop.reason == transport.KNOWN):
            raise
        return True  # 这一组读到旧的了
    return False


def _row_reason(reader, url, column):
    """列表上的这一行不读的原因：别站的链接；栏目里不采的子栏（器械、化妆品、图解）；同一篇文章在列表里出现第二次
    （一篇一条记录）。要读返回 None。"""
    key = reader.article_key(url) if reader.article_key else None
    if not _on_site(reader.site, url):
        return "off_site_link"
    if column and not re.search(column, url):
        return "outside_column"
    if key:
        return "duplicate_article" if _duplicate_article(reader.site, url, key, reader.articles) else None
    return None


def _seen_again(reader, url, page) -> str | None:
    """没有文章编号的站点（cde 等）：这个网址在这一段里见过吗（M39-R9）。第一次见：记下它在哪一页，返回 None。再见：同一页里是站上
    真把它列了两遍，返回 duplicate_article（算跳过）；跨页是翻页重叠或列表中途动了，返回 pager_overlap（不算跳过，不拿来平账）。
    别站的条目也一样（跨页再出现不许记两次跳过）。有文章编号的站点按编号认（_row_reason），这里不管。"""
    if reader.article_key:
        return None
    if url not in reader.urls:
        reader.urls[url] = page
        return None
    return "duplicate_article" if reader.urls[url] == page else "pager_overlap"


def _read_row(reader, url, attachments):
    """读列表上的一个详情页；读不出来的记下来（和接口站点的 ItemUnreadable 一样），接着读下一页。"""
    skip_attachments, record_page = attachments
    try:
        reader.page(url, skip_attachments=skip_attachments, record_page=record_page)
    except transport.Stop as stop:
        if stop.reason == transport.KNOWN:  # 读到旧的了：这一行已经读完，算走过的
            reader.rows_listed += 1
        raise
    except Exception as exc:  # noqa: BLE001 -- 这一页读不出来
        reader.skip(ItemUnreadable(url, _why(exc)))


def _page_rows(reader, driver, urls):
    """翻页驱动交出的每个详情页网址，配上（它在列表第几页，页内第几条），都从 0 数；驱动不报页号的站点，整个列表算一页（页号 None）。"""
    page, row = object(), 0
    for url in urls:
        reader.listed_any = True
        now = getattr(driver, "page", None)
        if now != page:
            page, row = now, 0
        yield now, row, url
        row += 1


def _driver_at(reader, request, page, pu=None):
    """这个列表的翻页驱动，直接从第 page 页读起（不取它前面的页）；这种驱动做不到直接取那一页，就返回 None。"""
    driver = reader.driver = make_driver(reader.site, reader.profile, request.query)
    if request.page_size:  # 补漏：这一轮换了每页条数（续读的段也照请求里的来，M39-R12）
        driver.size_override = request.page_size
    if page and not (hasattr(driver, "resume_at") and driver.resume_at(page, pu)):
        return None
    return driver


def _rows_replayed(reader, request, start_i):
    """老办法（老格式的续读位置，或翻页驱动做不到直接取那一页）：从第 1 页读起，前 start_i 个条目重放一遍、丢掉（记下它们的
    文章编号，后面重复的文章要认得出）。交出（页，页内第几条，网址，是不是续读位置上那一条）。"""
    driver = _driver_at(reader, request, 0)
    reader.seen_base = start_i
    with closing(driver.iter_detail_urls()) as urls:  # 读满不再要，浏览器就收工，不再翻下一页
        for n, (page, row, url) in enumerate(_page_rows(reader, driver, urls)):
            if n < start_i:
                if isinstance(url, str) and reader.article_key and reader.article_key(url):
                    reader.articles.add(reader.article_key(url))
                continue
            yield page, row, url, n == start_i


def _rows_from_page_head(reader, request, extra, start_i):
    """有页、没有锚的续读位置（M36 第一次交付写出的）：直接取记下的那一页，从页首读起；页内第几条只用来认出没读完附件的那一条。"""
    driver = _driver_at(reader, request, extra["page"], extra["pu"])
    if driver is None:
        yield from _rows_replayed(reader, request, start_i)
        return
    reader.seen_base = max(start_i - extra["row"], 0)
    with closing(driver.iter_detail_urls()) as urls:
        for page, row, url in _page_rows(reader, driver, urls):
            yield page, row, url, (page, row) == (extra["page"], extra["row"])


def _rows_after_anchor(reader, request, extra, start_i):
    """续读位置带锚（最后读完那一条的网址）：先取记下的那一页，在页内按网址找锚，找到了从它的下一条读起；这一页没有，退一页
    （直接取前一页，不是从头翻）再找；还没有，才从记下的那一页的页首读，回执记 resume_anchor_lost。按网址认、不按行号：站上
    发新条目旧条目往后挤、撤条目旧条目往前提，都不会漏掉没读过的条目。已读完的条目不重读，这不算跳过。"""
    anchor, page = extra["anchor"], extra["page"]
    for probe in ([page, page - 1] if page else [page]):
        driver = _driver_at(reader, request, probe, extra["pu"] if probe == page else None)
        if driver is None:
            continue
        with closing(driver.iter_detail_urls()) as urls:
            rows = _page_rows(reader, driver, urls)
            for found_page, row, url in rows:
                if found_page != probe:
                    break  # 这一页读完了，没有锚
                if _entry_url(url) == anchor:
                    reader.seen_base = start_i
                    reader.anchor_url, reader.anchor_page, reader.anchor_row = anchor, probe, row + 1
                    reader.anchor_pu = getattr(driver, "page_url", None)
                    first = True
                    for item in rows:
                        yield (*item, first)  # 第一条是锚的下一条：没读完的附件接着读
                        first = False
                    return
    reader.anchor_lost = True
    yield from _rows_from_page_head(reader, request, extra, start_i)


def _rows(reader, request, start):
    """列表上要读的各行：（页，页内第几条，网址，是不是续读位置上那一条）。按续读位置的格式选读法：带锚的找锚，有页没有锚的从页首读，
    老格式的重放。reader.seen_base 是第一行在整个列表里的序号。"""
    extra = reader.resume
    if extra["page"] is None:
        return _rows_replayed(reader, request, start[0])
    if extra["anchor"]:
        return _rows_after_anchor(reader, request, extra, start[0])
    return _rows_from_page_head(reader, request, extra, start[0])


def _entry_url(item) -> str:
    """列表上一个条目的网址：驱动交出的是网址，或（M39-R9）读不到的条目 ItemUnreadable、不必打开的条目 EntrySkipped——它们都带网址。"""
    return item if isinstance(item, str) else item.url


def _row_done(reader, seen, page, row, url):
    """列表上这一行读完了（读到的、读不到的、跳过的都算）：续读位置的锚记成它。"""
    reader.position, reader.row = seen + 1, row + 1  # 下一页列表要在这之后才取，停在那里就从下一项接
    reader.anchor_url, reader.anchor_page, reader.anchor_row, reader.anchor_pu = url, page, row + 1, reader.page_url
    reader.rows_listed += 1


def _list_row(reader, request, item, url, column, attachments, page_now) -> None:
    """列表上的一个条目的去处（M39-R9、R12）：读不到（本站链接样式不认识、找不到链接）；跳过（驱动认出的同页重复、别站、不采的子栏、
    同一页里再出现）；跨页再出现（pager_overlap：不读，不算跳过，记进 overlaps，不拿来平账）；补漏时库里已有的（只记数）；其余读。"""
    if isinstance(item, ItemUnreadable):
        reader.skip(item)
        return
    if isinstance(item, EntrySkipped):
        reader.skipped.append({"url": item.url, "reason": item.reason})
        return
    again = _seen_again(reader, url, page_now)
    if again == "pager_overlap":
        shown = None if page_now is None else page_now + 1
        first = reader.urls[url]
        reader.overlaps.append({"url": url, "page": shown, "first_page": None if first is None else first + 1})
    elif again or (reason := _row_reason(reader, url, column)):
        reader.skipped.append({"url": url, "reason": again or reason})
    elif request.fill and _stored_page(reader.site, url, request.query):
        reader.fill_known += 1
    else:
        _read_row(reader, url, attachments)


def _stored_page(site, url, entry) -> bool:
    """库里已经有这个入口的这个页面的现行记录（补漏时不读正文，只记数；M39-R12）。没配资料库（单元测试）是 False。只读、有界。"""
    engine = _fabric_reader()
    if engine is None:
        return False
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout='10s'"))
        return conn.execute(text(
            "SELECT 1 FROM fabric_versions WHERE source_id = :s AND NOT is_demo AND source_record_id = :u AND replaced_by IS NULL "
            "AND COALESCE(payload->>'entry', payload->>'source_url') = :q LIMIT 1"), {"s": site, "u": url, "q": entry}).first() is not None


def _read_detail_pages(request, reader, start):
    """列表网页站点：父项是列表入口通向的各个详情页。续读位置带锚时，直接取记下的那一页、在页里找到锚、从它的下一条读起，
    不取前面的列表页（_rows_after_anchor）。"""
    start_a, start_recorded = start[1:3]
    if request.query not in reader.profile.get("start_urls", []):
        raise FabricError("unknown_start_url", "列表入口不在该站点配置的 start_urls 里")
    if reader.resume["pu"] and not _on_site(reader.site, reader.resume["pu"]):
        raise FabricError("invalid_cursor", "续读位置无效")
    column = (reader.profile.get("list_filters") or {}).get(request.query)
    reader.rows_listed, seen = 0, None
    if reader.resume["anchor"] and not start_recorded and not start_a and not reader.article_key:
        reader.urls[reader.resume["anchor"]] = reader.resume["page"]  # 续读：上一段最后读到的那一条，它上一次在哪一页（M39-R9）
    with closing(_rows(reader, request, start)) as rows:
        for page_now, row_now, item, first in rows:
            seen = reader.seen_base if seen is None else seen + 1
            url = _entry_url(item)
            reader.position, reader.list_page, reader.row, reader.started = seen, page_now, row_now, True
            reader.page_url = getattr(reader.driver, "page_url", None)
            _list_row(reader, request, item, url, column, (start_a if first else 0, not (first and start_recorded)), page_now)
            _row_done(reader, seen, page_now, row_now, url)
    if not reader.listed_any:
        raise FabricError("list_empty", LIST_EMPTY)


def _api_row(reader):
    """接口站点：这一条在哪一页（接口地址）、页内第几条。拉取函数换页时把新的一页写进 progress["url"]，页内行数从 0 重数。"""
    url = reader.api_progress.get("url")
    if url is not None and url != reader.api_url:
        reader.api_url, reader.api_row = url, 0
    return reader.api_url, reader.api_row


def _why(exc) -> str:
    """失败原因：异常类名加信息里的关键一句（第一行，最长 200 字）。网址里的查询串和 key=值 这类写法可能带密钥，
    先去掉。"""
    line = next((part.strip() for part in str(exc).splitlines() if part.strip()), "")
    line = re.sub(r"(https?://[^\s?#]+)[?#]\S*", r"\1", line)
    line = re.sub(r"(?i)\b(\w*(?:key|token|secret|password)\w*)=\S+", r"\1=***", line)
    return type(exc).__name__ + ("：" + line[:200] if line else "")


def _stopped_at(reader, start):
    """在父项中途停下（不是附件中途）的续读位置。还没走到起点那一项（重放时停下），位置原样不动，不倒退。"""
    return start if (reader.group, reader.position) == (start[3], start[0]) else (reader.position, 0, False)


def read_site(request) -> dict:
    """site_crawler 插件入口；返回值形状与 read_public 其他插件相同。
    续读位置 cursor = {"i": 第几个父项（详情页 / 已存父文档 / 列表里第几个详情页或记录；分组读取是组内第几条）, "a": 该父项下第几个附件,
    "p": 1 表示这个父项的页面版本已经保存、续读时只为拿附件链接重取页面, "g": 分组读取时第几组（0 不写）}。
    重放到续读位置途中停下，位置原样不动。"""
    reader = _Reader(request)
    error, stop, exhausted, resume = None, "upstream_exhausted", False, None
    start = (0, 0, False, 0)
    try:
        start = _cursor(request)
        reader.resume = _cursor_extra(request)
        reader.position, reader.group = start[0], start[3]
        if request.query in {"by_url", "stored_attachments"}:
            _read_named(request, reader, start)
        elif reader.profile.get("source_type") in ("api", "table_page", "json_list"):
            _read_site_records(request, reader, start)
        else:
            _read_detail_pages(request, reader, start)
        exhausted = True
    except _Resume as stopped:
        stop, resume = stopped.reason, (reader.position, stopped.attachment, stopped.page_recorded)
    except transport.Stop as stopped:
        # 读到旧的了（增量读取）：没有下一页要接
        stop, resume = stopped.reason, None if stopped.reason == transport.KNOWN else _stopped_at(reader, start)
    except FabricError as exc:
        error, stop = {"code": exc.code, "message": exc.message}, "source_failed"
    except Exception as exc:  # noqa: BLE001 -- 页面抓取失败如实记录，已读原件单独保留
        error = {"code": "source_read_failed", "message": "站点读取失败：" + _why(exc)}
        stop = "source_failed"
        logger.error("站点 {} 读取失败：{}", reader.site, error["message"])
    if reader.unread and stop in ("upstream_exhausted", transport.KNOWN) and error is None:
        # 读到底（或读到旧的）了，但有几条没读到：不能说读完。有版本的是“部分完成”，一个版本也没有的是“失败”（records._close_run）
        first = reader.unread[0]
        error = {"code": "items_unread",
                 "message": f"有 {len(reader.unread)} 条读不到，如 {first['url']}：{first['reason']}"}
        stop = "items_unread"
    return _site_read_result(request, reader, exhausted, stop, error, resume)


def _site_read_result(request, reader, exhausted, stop, error, resume) -> dict:
    next_continuation = None
    if resume and error is None:
        next_continuation = {
            "cursor": json.dumps({"i": resume[0], "a": resume[1], "p": int(resume[2]), **({"g": reader.group} if reader.group else {}),
                                  **_page_position(reader),
                                  **(_moved_position(reader) if hasattr(reader.driver, "reread_rows") else {})}),
            "read_count": reader.group or resume[0],  # 读到第几组 / 第几条
        }
    return {
        "records": [r for r in reader.records if r is not None],
        "complete": False,
        "upstream_pagination_exhausted": exhausted and error is None,
        # 列表翻到了底（翻过最后一页，或翻到 history_from 以前），不管有没有条目读不到（items_unread）：计划状态据此记
        # bottom_reached_at（M37-R6）。有条目读不到时上面一项是 False
        "bottom_reached": exhausted,
        # 列表为什么到头（M43-R2）：只在列表翻到了底的这一段记；按网址规律翻页以外的翻页方式没有这一项
        **({"bottom_reason": reader.driver.bottom_reason}
           if exhausted and getattr(reader.driver, "bottom_reason", None) else {}),
        "stop_reason": stop,
        "error": error,
        "source_total": getattr(reader.driver, "total", None),
        "rows_listed": reader.rows_listed,
        # 列表网页站点读第 1 页时，第 1 页实际列出的行数（M39 闸门核站点配置的 page_size 用）；从别的页读起的这一段没有
        "first_page_rows": getattr(reader.driver, "first_page_rows", None),
        # 分页控件上显示的最后一页（只有点击翻页的站点读得到；取不到是 None）：闸门拿它和总数、每页条数对（翻页器有上限 pager_capped）
        "last_page": getattr(reader.driver, "last_page", None),
        # 列表数据直读：站上自己重复、并成一条的行（M38-R2）；别的读法没有这两项
        **({"dup_rows": reader.driver.dup_rows, "dup_ids": reader.driver.dup_ids}
           if hasattr(reader.driver, "dup_rows") else {}),
        # 列表在读的中途动了（站上总数变多），翻页多读了一遍的行（移动重读，M39-R7）：不算重复行；只有列表数据直读有这一项
        **({"reread_rows": reader.driver.reread_rows} if hasattr(reader.driver, "reread_rows") else {}),
        **({"resume_anchor_lost": True} if reader.anchor_lost else {}),
        "count_drift": None,
        "next_continuation": next_continuation,
        "attachment_coverage": reader.coverage,
        "unread_items": reader.unread,
        "group_counts": list(getattr(reader, "group_info", {}).values()),
        # 跨页再出现的条目（翻页重叠或列表中途动了，M39-R9、R12）：网址、这一次在第几页、上一次在第几页；补漏时库里已有、没读正文的行数
        "pager_overlaps": getattr(reader, "overlaps", []),
        "fill_known": getattr(reader, "fill_known", 0) if getattr(request, "fill", False) else None,
        "skipped_items": reader.skipped,
    }


def _page_position(reader) -> dict:
    """续读位置里新格式的几项：列表第几页和页内第几条（page、row；按“下一页”链接翻页的站点还有这一页的网址 pu），
    或接口站点这一页的接口地址（nx，api_key 不记）和页内第几条。太长放不进续读位置的不记（下一段按老办法重放）。"""
    if not reader.started and (reader.resume["page"] is not None or reader.resume["nx"]):
        return {key: value for key, value in reader.resume.items() if value is not None}  # 这一段还没读到任何一条：位置原样
    if reader.anchor_url and reader.anchor_page is not None:  # 读完过条目：位置是最后读完的那一条（锚）所在的页、这一页已读完几条
        return {"page": reader.anchor_page, "row": reader.anchor_row, "anchor": reader.anchor_url,
                **({"pu": reader.anchor_pu} if reader.anchor_pu else {})}
    if reader.api_url:
        url = re.sub(r"([?&])api_key=[^&]*&?", r"\1", reader.api_url).rstrip("?&")
        return {"nx": url, "row": reader.api_row} if len(url) <= 3000 else {}
    if reader.list_page is None:
        return {}
    return {"page": reader.list_page, "row": reader.row, **({"pu": reader.page_url} if reader.page_url else {})}


def _parsed_text(parsed):
    """解析结果 → (标题, 清洗正文, 发布时间)。"""
    title, clean_text = parsed.get("title") or "", parsed.get("markdown") or ""
    return title, clean_text, source_time(parsed.get("publish_date") or None, "site_publish_date")


def _withdrawal(data, facts):
    """撤下的记录（ops/withdraw_records.py 写的墓碑原件）：facts 带 publication_state 和原因，检索读成 withdrawn，
    知识库撤下（store.index_publication.TOMBSTONES）。"""
    if data.get("publication_state") == "withdrawn":
        facts.update(publication_state="withdrawn", withdraw_reason=data.get("withdraw_reason") or "")
    return facts


def _web_capture_fields(data):
    parsed = data.get("parsed") or {}
    facts = _withdrawal(data, {
        "role": "web_capture",
        "parse_method": parsed.get("parse_method"),
        "attachment_record_ids": [a.get("record_id") for a in data.get("attachments", [])],
        "extra": parsed.get("extra") or {},
    })
    return (facts, *_parsed_text(parsed))


def _site_record_fields(data):
    parsed = data.get("parsed") or {}
    facts = _withdrawal(data, {
        "role": "site_record",
        "parse_method": parsed.get("parse_method"),
        "structured": parsed.get("structured_data") or {},
        "extra": parsed.get("extra") or {},
        "attachment_record_ids": [a.get("record_id") for a in data.get("attachments", [])],
        "source_fields_kept": data.get("raw") is not None,
    })
    return (facts, *_parsed_text(parsed))


def _legacy_capture_fields(data):
    parsed = data.get("parsed") or {}
    facts = {"role": "legacy_capture", "capture_kind": data.get("kind"), "parse_method": "legacy_documents_markdown"}
    return (facts, *_parsed_text(parsed))


def _attachment_fields(data):
    facts = {
        k: data.get(k)
        for k in ("parent_record_id", "file_name", "file_ext", "sha256", "size", "store_path", "discovered_from")
    }
    facts["role"] = "attachment"
    # 所属页面的标题、文号（附件进知识库时写在开头），发布日期就是附件的发布日期（附件自己没有日期）
    parent = data.get("parent") or {}
    for key in ("title", "doc_number", "publish_date", "about", "label"):
        if parent.get(key):
            facts["parent_" + key] = parent[key]
    published = source_time(parent.get("publish_date") or None, "parent_publish_date")
    return facts, data.get("file_name") or "", "", published


# role → (它必须带的 schema 版本, 它的 (facts, 标题, 清洗正文, 发布时间) 投影)
_CAPTURE_ROLES = {
    "web_capture": (WEB_SCHEMA, _web_capture_fields),
    "site_record": (RECORD_SCHEMA, _site_record_fields),
    "legacy_capture": (LEGACY_SCHEMA, _legacy_capture_fields),
    "attachment": (ATT_SCHEMA, _attachment_fields),
}


def _expected_capture_id(role, data):
    """这个 role 的原件必须登记在哪个来源记录号下。"""
    if role == "attachment":
        return attachment_record_id(data.get("parent_record_id") or "", data.get("key") or data.get("url") or "")
    if role in ("site_record", "legacy_capture"):
        return data.get("record_id")
    return data.get("url")


def project_capture(source_id: str, item: ArchiveRecord) -> dict:
    """web_capture / site_record / attachment 原件的确定性投影。附件正文不在这里，由加工层产出。"""
    try:
        data = json.loads(item.raw_content)
    except ValueError:
        raise FabricError("invalid_source_fields", "站点原件不是合法 JSON") from None
    role = data.get("role") if isinstance(data, dict) else None
    kind = _CAPTURE_ROLES.get(role) if isinstance(role, str) else None
    if kind is None or data.get("schema_version") != kind[0]:
        raise FabricError("invalid_source_fields",
                           "站点原件不符合 web_capture / site_record / attachment / legacy_capture 契约")
    facts, title, clean_text, published = kind[1](data)
    if _expected_capture_id(role, data) != item.source_record_id or data.get("site") != source_id:
        raise FabricError("native_id_mismatch", "站点原件的链接或来源与记录不一致")
    if role in ("web_capture", "site_record") and SITE_PROFILES.get(source_id, {}).get("single_clean_text"):
        # 正文只有一份：清洗段从原件 /parsed/markdown 洗出的 derived_clean_text。投影里不再放一份提取器原样输出
        # （以前两份字数不同，下游不知该用哪份）
        clean_text = ""
    return {
        "record_kind": "document",
        "title": title,
        "source_url": data.get("url") or None,
        "clean_text": clean_text,
        "facts": facts,
        "field_locators": {},
        "event_time": None,
        "source_published_at": published.model_dump(mode="json") if published else None,
        "source_updated_at": None,
        "parser_version": "datafabric.site." + role + ".v1",
    }
