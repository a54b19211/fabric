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
入口网址可以带 “#…” 区分同一页面的不同页签，打开时去掉。
"""

import json
import re

from loguru import logger

from fetch import transport
from fetch.pagination import JsClickDriver, open_list_page
from fetch.site_profiles import DEFAULT_HEADERS
from store.record_models import make_uuid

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
        self.total = None  # 站上总行数：页面要回的列表数据自己报的 total（读到第一页后才有）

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
                if self.spec.get("tab") and not data.get("total"):
                    self.total = 0
                    logger.info(f"[列表数据] {self.start_url} 这个页签现在 0 行")
                    return  # 空页签没有分页控件
                data = self._act(page, api, lambda: self._pager(page, ".layui-laypage-limits select")
                                 .select_option(PAGE_SIZE))
                current = 1
                skip_pages = resume_at // size
                if skip_pages:
                    current = skip_pages + 1
                    data = self._act(page, api, lambda: self._jump(page, current))
                    if not emit([None] * (skip_pages * size)):  # 前面的行：读取方按位置丢掉，只给占位
                        return
                total = data.get("total", 0)
                self.total = _count(total)
                logger.info(f"[列表数据] {self.start_url} 共 {total} 行，从第 {current} 页读")
                while current <= self.max_pages:
                    rows = data.get("records") or []
                    if not rows:
                        return
                    if not emit([r for r in (self._record(row) for row in rows) if r]):
                        return
                    if current >= (data.get("pages") or 0) or current >= self.max_pages:
                        return
                    data = self._act(page, api, lambda: self._pager(
                        page, self.site_cfg["pagination"]["next_btn_selector"]).click())
                    if data.get("current") != current + 1:
                        raise RuntimeError(f"翻页后列表数据页号不对：要第 {current + 1} 页，回的是 {data.get('current')}")
                    current += 1
            finally:
                browser.close()

    @staticmethod
    def _act(page, api, action) -> dict:
        """点一下页面控件，等页面要回的那份列表数据（{records, total, pages, current}）。"""
        transport.wait(page.url)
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
    def _pager(page, selector):
        """当前显示的那个分页控件里的元素（页面上每个页签各有一个分页控件，隐藏的不算）。"""
        for el in page.query_selector_all(".layui-laypage " + selector if not selector.startswith(".layui-laypage ")
                                          else selector):
            if el.is_visible():
                return el
        raise RuntimeError(f"没找到分页控件：{selector}")

    def _jump(self, page, number: int):
        self._pager(page, ".layui-laypage-skip input").fill(str(number))
        self._pager(page, ".layui-laypage-btn").click()

    @staticmethod
    def _choose(page, index: int, value: str):
        """layui 下拉框：点开第 index 个（只数显示的），再点值为 value 的选项。"""
        boxes = [el for el in page.query_selector_all(".layui-form-select") if el.is_visible()]
        boxes[index].query_selector(".layui-select-title").click()
        option = boxes[index].query_selector(f"dd[lay-value={json.dumps(value, ensure_ascii=False)}]")
        if option is None:
            raise RuntimeError(f"下拉框里没有这个选项：{value}")
        option.click()

    def _record(self, row: dict) -> dict | None:
        key, title, date, fields = self.spec["row"](row)
        if not key:  # 没有受理号、也没有站上的内部编号：认不出是哪一条，不出记录，留下日志
            logger.warning(f"[列表数据] {self.start_url} 有一行认不出身份，没出记录：{json.dumps(row, ensure_ascii=False)[:300]}")
            return None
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
