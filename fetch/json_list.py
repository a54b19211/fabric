"""列表数据直读：栏目页用前端脚本向站点要列表数据（JSON），再画成表格。这里照常用浏览器打开栏目页、点页面自己的
控件（页签、筛选、每页条数、跳页、下一页），只读页面收到的那份 JSON，一行一条记录。

不自己拼请求：请求由页面脚本发出（CDE 的地址带一次性签名参数），我们只等它的响应。和表格直提（JsClickDriver
的 iter_table_data）比：
  - 隐藏字段也在（默示许可的内部编号、数据保护的受理号、各表的状态）；
  - 续读不用从第 1 页重放：用分页控件的“到第 N 页”直接跳过去，前面的行只给占位（读取方本来就丢掉）；
  - 没有受理号列的表（附条件批准）也是一行一条，身份由站点配置给出。

站点配置（fetch/sites/*.py）：
  "source_type": "json_list",
  "pagination": {"type": "json_list", "next_btn_selector": …},
  "json_lists": {列表入口网址: {...}} 每个入口一份：
      api        响应地址里要有的一段（如 "getMenuListHc"）
      tab        要先点的页签文字（不给就是默认页签）
      selects    {第几个下拉框: 选项值}，在读之前选好（受理品种的年度选“全部”是 {0: ""}），选完点 submit
      submit     查询按钮（默认 button.searchBtn）
      row        函数：一行 JSON → (身份, 标题, 日期, 正文字段 {中文名: 值})；身份为空的行不出记录
      extra      函数（可不给）：正文字段 → 规范化字段，进记录的 extra
站上自己重复的行（身份相同、各栏完全相同，如受理品种里同一受理号列了两遍）并成一条：第二行起不出记录，回执记 dup_rows（条数）
和 dup_ids（受理号，没有受理号的用身份），对账表按它平账（M38-R2）。身份相同但内容不同的不并、不计数，照出记录（存成同一条的新版本），
对账时会留下差额。
重复按整个周期认（M39-R7）：
  - 一段读取之内：这里认（self.seen，含续读那一页里上一段已经读过的前半页），交给读取方一个 DupRow；计数由读取方读到这一行时才记
    （fetch/site_crawler.py · _one_record）：这一页被翻出来了、读取方额度用完没读到的行不记，下一段重读时才记，续读跳回去重读的前半页
    （续读位置以前的行，读取方丢掉）也不记，所以一对重复行不重复记、不漏记；
  - 孪生行在周期的前面几段：读取方按库里查（_Reader.dup_in_cycle）：这个身份的现行版本各栏相同、而且是这个周期前面几段读到的，
    记 1 行重复。上一周期存的旧版本不算。
列表在读的中途动了（M39-R7 补）：翻页和续读都按行序走，站上在前面加了 k 行，后面的行整体往后挪 k 行，下一次取页会把刚读过的 k 行再读一遍。
这种重读不是站上重复的行，要靠站上总数认：这一次取页的总数比上一次取页多 k，从这次取页后要读的第一行起，连续碰到的"已读过、各栏相同"的行，
最多 k 行交出 ReRead（移动重读），不交 DupRow；一页不够 k 行的接着算下一页；碰到第一条没读过的行就不再算。读取方读到 ReRead 才记
reread_rows。一段之内（两次取页都在这一段里）在这里认；跨段的（上一段最后一次取页的总数记在续读位置里，这一段的第一次取页和它比）
由读取方按库里查（_Reader.reread_in_cycle）。总数没变或变少的，都照上面的重复判法。
行序：站上的每一行都占一个位置（重复行交出 DupRow、认不出身份的行交出 None），续读位置的"第几条"就是它在整个列表里的真实行序，
所以续读跳到的那一页正好是该读的那一页，不会因为前面并掉了几行而往前多读半页。
入口网址可以带 “#…” 区分同一页面的不同页签，打开时去掉。
"""

import json
import re

from loguru import logger

from fetch import transport
from fetch.pagination import JsClickDriver, open_list_page
from fetch.site_profiles import DEFAULT_HEADERS
from store.record_models import DupRow, ReRead, make_uuid

PAGE_SIZE = "50"  # 分页控件里最大的每页条数，翻页次数少
_WAIT_MS = 20000


def _count(value):
    """列表数据报的总行数：非负整数才算，别的（缺、布尔、负数）当不知道。"""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class JsonListDriver(JsClickDriver):
    """一行 JSON 一条记录（parse_method=json_row），每翻一页交一批。"""

    def __init__(self, site_key: str, profile: dict, start_url: str):
        super().__init__(site_key, profile, start_url)
        self.spec = profile["json_lists"][start_url]
        self.page_url = start_url.split("#", 1)[0]
        self.total = None  # 站上总行数：页面要回的列表数据自己报的 total（读到第一页后才有；报 0 的空页签是 0，没报是 None）
        self.seen: dict[str, dict] = {}  # 这一段读过的行：身份 → 正文字段，认站上自己重复的行
        self.dup_rows, self.dup_ids = 0, []  # 站上自己重复、并掉的行数和它们的受理号（回执 dup_rows、dup_ids）；读取方读到才记
        self.reread_rows = 0  # 列表中途动了、翻页多读了一遍的行数（回执 reread_rows，M39-R7）；读取方读到才记
        # 站上总数：这一段读到的第一页的、最后一次取页的（续读位置记它，下一段第一次取页和它比）；一段之内两次取页之间总数多 k，
        # 下一页开头的 k 行内"已读过、各栏相同"的是移动重读（reread_left：这一块里还剩几行可以算）
        self.start_total, self.last_total, self.reread_left = None, None, 0

    def iter_table_data(self, resume_at: int = 0):
        yield from self._stream(lambda emit: self._crawl(emit, resume_at))

    def _crawl(self, emit, resume_at: int) -> None:
        from playwright.sync_api import sync_playwright

        api, size = self.spec["api"], int(PAGE_SIZE)
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled",
                      *transport.site_only(self.page_url)],
            )
            try:
                page = browser.new_context(user_agent=DEFAULT_HEADERS["User-Agent"], locale="zh-CN").new_page()
                transport.wait(self.page_url)
                transport.note_list()
                with page.expect_response(lambda r: api in r.url, timeout=30000 + _WAIT_MS):
                    open_list_page(page, self.page_url)
                if self.spec.get("tab"):
                    data = self._act(page, api, lambda: page.locator(
                        "li", has_text=re.compile("^" + re.escape(self.spec["tab"]) + "$")).first.click())
                if self.spec.get("selects"):  # 选好筛选条件，再点页面的“查询”按钮，页面才去要数据
                    for index, value in self.spec["selects"].items():
                        self._choose(page, index, value)
                    data = self._act(page, api, lambda: page.locator(self.spec.get("submit", "button.searchBtn"))
                                     .first.click())
                if self.spec.get("tab") and not data.get("total") and not data.get("records"):
                    # 空页签（页面显示“暂无内容”，没有分页控件）：站上的列表数据报 total=0 才是 0 行（读取方当读到底、不算失败）；
                    # 没有 total、也没有行是“没解析到”，total 留 None，读取方报 list_empty（M37-R1）
                    self.total = _count(data.get("total"))
                    logger.info(f"[列表数据] {self.start_url} 这个页签现在 {self.total} 行")
                    return
                data = self._act(page, api, lambda: self._pager(page, ".layui-laypage-limits select")
                                 .select_option(PAGE_SIZE))
                self.total, self.last_page = _count(data.get("total")), self._read_last_page(page)  # 翻页器有上限就失败（pager_capped）
                self._check_pager(size)
                current = 1
                skip_pages = resume_at // size
                if skip_pages:
                    current = skip_pages + 1
                    data = self._act(page, api, lambda: self._jump(page, current))
                self._begin(data)  # 这一段读的第一页：记总数（M39-R7 移动重读要它）
                if skip_pages and not emit([None] * (skip_pages * size)):  # 前面的行：读取方按位置丢掉，只给占位
                    return
                logger.info(f"[列表数据] {self.start_url} 共 {self.total} 行，从第 {current} 页读")
                self._read_pages(emit, data, current, lambda: self._act(page, api, lambda: self._pager(
                    page, self.site_cfg["pagination"]["next_btn_selector"]).click()))
            finally:
                browser.close()

    def _begin(self, data) -> None:
        """这一段要读的第一页的列表数据到手了：站上总数（没报就是 None，不当 0）；它也是移动重读比较的起点。"""
        self.total = self.start_total = self.last_total = _count(data.get("total"))

    def _note_total(self, data) -> None:
        """又取了一页：总数比上一次取页多 k（k 大于 0），这一页开头的 k 行算移动重读的候选（一页不够 k 行的，接着算下一页，所以累加）；
        总数没变或变少的不动。"""
        total = _count(data.get("total"))
        if total is None:
            return
        if self.last_total is not None and total > self.last_total:
            self.reread_left += total - self.last_total
        self.last_total = total

    def _read_pages(self, emit, data, current, next_page) -> None:
        """从第 current 页（data 是它的列表数据，页号从 1 数）起，翻一页交一页；next_page() 点“下一页”并回新一页的列表数据。
        每一行占一个位置：交出的一批和站上这一页的行一一对应（重复行是 DupRow，认不出身份的行是 None）。"""
        while current <= self.max_pages:
            rows = data.get("records") or []
            if not rows:
                return
            if not emit([self._record(row) for row in rows]):
                return
            if current >= (data.get("pages") or 0) or current >= self.max_pages:
                return
            data = next_page()
            if data.get("current") != current + 1:
                raise RuntimeError(f"翻页后列表数据页号不对：要第 {current + 1} 页，回的是 {data.get('current')}")
            self._note_total(data)  # 总数比上一次取页多了：这一页开头的几行可能是刚读过的（移动重读）
            current += 1

    @staticmethod
    def _act(page, api, action) -> dict:
        """点一下页面控件，等页面要回的那份列表数据（{records, total, pages, current}）。"""
        transport.wait(page.url)
        transport.note_list()
        try:
            with page.expect_response(lambda r: api in r.url, timeout=_WAIT_MS) as info:
                action()
        except Exception:
            transport.note_error()  # 等不到页面要回的列表数据（超时、控件点不了）
            raise
        transport.note_page(info.value)
        body = info.value.json()
        if body.get("code") != 200 or not isinstance(body.get("data"), dict):
            raise RuntimeError(f"列表数据不是预期的格式：code={body.get('code')}")
        return body["data"]

    @staticmethod
    def _choose(page, index: int, value: str):
        """layui 下拉框：点开第 index 个（只数显示的），再点值为 value 的选项。"""
        boxes = [el for el in page.query_selector_all(".layui-form-select") if el.is_visible()]
        boxes[index].query_selector(".layui-select-title").click()
        option = boxes[index].query_selector(f"dd[lay-value={json.dumps(value, ensure_ascii=False)}]")
        if option is None:
            raise RuntimeError(f"下拉框里没有这个选项：{value}")
        option.click()

    def _record(self, row: dict) -> dict | DupRow | ReRead | None:
        """一行 → 一条记录；站上自己重复的行是 DupRow（带受理号，计数由读取方读到它时记）；列表中途动了、翻页多读的一遍是 ReRead
        （移动重读，不算重复行）；认不出身份的行是 None。"""
        key, title, date, fields = self.spec["row"](row)
        if not key:  # 没有受理号、也没有站上的内部编号：认不出是哪一条，不出记录，留下日志
            logger.warning(f"[列表数据] {self.start_url} 有一行认不出身份，没出记录：{json.dumps(row, ensure_ascii=False)[:300]}")
            self.reread_left = 0
            return None
        if self.reread_left > 0:  # 总数多了 k：从这一页起连续碰到的"已读过、各栏相同"的行，最多 k 行是移动重读
            if key in self.seen and self.seen[key] == fields:
                self.reread_left -= 1
                return ReRead(fields.get("受理号") or key, self.reread_left)
            self.reread_left = 0  # 碰到第一条没读过的行：不再算，后面的照原来的判法
        if key in self.seen and self.seen[key] == fields:  # 站上自己重复的一行：各栏完全相同，并成一条
            return DupRow(fields.get("受理号") or key)
        if key in self.seen:
            logger.warning(f"[列表数据] {self.start_url} 身份 {key} 有两行内容不同，没并：{json.dumps(row, ensure_ascii=False)[:300]}")
        self.seen[key] = fields
        body = "\n".join(f"{k}：{v}" for k, v in fields.items() if v not in (None, ""))
        return {
            # 身份按页面地址（不带 “#页签”）：同一行从“拟公示”到“纳入名单”是同一条记录的新版本
            "uuid": make_uuid(f"{self.page_url}#{key}"),
            "title": title,
            "publish_date": date,
            "markdown": f"# {title}\n\n{body}",
            "structured_data": {"title": title, "publish_date": date, "category": self.spec.get("name", ""),
                                "summary": "", "fields": fields, "raw": row},
            "parse_method": "json_row",
            "attachment_links": [],
            "extra": (self.spec.get("extra") or (lambda f: {}))(fields),  # 规范化字段（站点配置给出），原值不动
            "source_url": self.start_url,
            "source_site": self.site_key,
        }
