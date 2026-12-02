"""
翻页驱动层 —— 封装三种翻页策略，对外统一暴露 iter_detail_urls()（逐页产出详情页链接）。

策略说明：
  - UrlPatternDriver  : 翻页 URL 按规律生成（如 index.html / index_1.html）
  - CssNextBtnDriver  : 翻页靠找下一页按钮的 href（静态 HTML，无 JS）
  - JsClickDriver     : 翻页靠 Playwright 点击按钮（JS 动态渲染，覆盖基类）

新增翻页方式：继承 BasePaginationDriver，在 make_driver() 里注册即可。
"""

import concurrent.futures
import json
import queue
import re
import threading
from abc import ABC, abstractmethod
from urllib.parse import urljoin, urlparse

from loguru import logger

from clean.excel_parser import _rows_to_markdown
from fetch import transport
from fetch.site_profiles import DEFAULT_HEADERS, SITE_PROFILES
from fetch.web_client import fetch_page
from store.record_models import EntrySkipped, FabricError, ItemUnreadable, make_uuid


def same_site(url_pattern: str, url: str) -> bool:
    """url 的主机是站点主机（站点配置里 url_pattern 的主机部分，如 "fda.gov/news-events/..." 取 "fda.gov"）或它的子域。"""
    host = (url_pattern or "").split("/")[0].lower()
    name = (urlparse(url).hostname or "").lower()
    return bool(name) and (name == host or name.endswith("." + host))


def open_list_page(pw_page, url: str, timeout: int = 30000) -> None:
    """浏览器打开列表页（等网络空闲），记它这次响应的状态码；打不开记一个 error。只加计数，行为同 pw_page.goto。
    超时或连不上：等 5 秒在同一段里再打开一次（transport.open_again，M39-R13）；翻页、跳页这些页面里的操作不走这里，不重试。"""
    response = transport.open_again(lambda: pw_page.goto(url, wait_until="networkidle", timeout=timeout), url, listed=True)
    transport.note_page(response)  # goto 在没有发生导航时回 None：note_page 不记


# ===================================================================
#  基类
# ===================================================================

class BasePaginationDriver(ABC):
    """
    翻页采集基类，定义通用骨架：
      拿列表页 → 提取详情链接 → 判断下一页 → 循环
    """

    def __init__(self, site_key: str, profile: dict, start_url: str):
        self.site_key = site_key
        self.profile = profile
        self.start_url = start_url
        self.site_cfg = SITE_PROFILES.get(site_key, {})
        self.max_pages = profile.get("max_pages", 1)
        self.wait_sel = self.site_cfg.get("wait_selector")
        self.disable_resources = self.site_cfg.get("disable_resources", True)
        self.solve_cloudflare = self.site_cfg.get("solve_cloudflare", False)
        self.use_simple_fetch = self.site_cfg.get("use_simple_fetch", False)
        self.total = None  # 站上总条数：分页控件上的“共 N 条”（站点配置 total_selector）；读不到是 None
        self.page = None  # 刚交出去的列表页是第几页（从 0 数），续读位置记它；不报页号的驱动是 None
        self.page_url = None  # 同上，这一页的网址（只有按“下一页”链接翻页的驱动才记，续读靠它直接取这一页）
        self._from_page, self._from_url = 0, None  # 续读：从第几页读起（resume_at 设）

    reports_bottom_reason = False  # 只有按网址规律翻页的驱动记"列表为什么到头"（M43-R2）；别的翻页方式没有 bottom_reason
    bottom_reason = None  # last_page_404 / before_history_from / empty_page / max_pages；只记原因，不改任何翻页和停下的判断

    def _bottom(self, reason: str) -> None:
        """列表到头了，记原因（M43-R2）。不报原因的驱动什么也不记。"""
        if self.reports_bottom_reason:
            self.bottom_reason = reason

    first_page_rows = None  # 第 1 页实际列出的行数（回执 first_page_rows）；这一次读取不是从第 1 页读起的是 None
    size_override = None  # 补漏（M39-R12）：请求里给的每页条数，比站点配置优先；不给就照站点配置
    last_page = None  # 分页控件上显示的最后一页（回执 last_page）；取不到是 None
    _pages_listed = 0  # 这一次读取交出了几页（类属性给默认值：测试里绕过 __init__ 的替身驱动也能用）
    _first_page_entries = None  # 点击翻页的列表：第 1 页上列表条目元素的个数（站点配置有 wait_selector 才数；没有就数链接）

    def _note_first_page(self, count: int) -> None:
        """记下第 1 页列出了几行（M39 闸门拿它核站点配置的 page_size）：只在这一次读取从第 1 页读起、而且是交出的第一页时记；
        从别的页读起的不记。只记数，不改读取。"""
        if self._pages_listed == 0 and getattr(self, "_from_page", 0) == 0:
            self.first_page_rows = count
        self._pages_listed += 1

    def resume_at(self, page: int, page_url: str | None = None) -> bool:
        """续读：直接从列表第 page 页（从 0 数）读起，不取它前面的列表页。能直接取这一页就返回 True；这种翻页驱动做不到
        就返回 False，调用方照老办法从头重放。"""
        return False

    def iter_detail_urls(self):
        """
        模板方法：逐页 yield 详情页 URL，边翻页边产出，不等全部列表页采集完。
        JsClickDriver 会覆盖此方法，其余子类复用。
        """
        history_from = self.site_cfg.get("history_from")
        for page in self._iter_list_pages():
            if history_from and self.site_cfg.get("list_row_selector"):
                rows = self._dated_rows(page)
                self._note_first_page(len(rows))
                urls = [url for url, day in rows if not day or day >= history_from]
                older = any(day and day < history_from for _, day in rows)
                logger.info(f"  提取到 {len(rows)} 条详情页链接，{len(rows) - len(urls)} 条早于 {history_from}")
                if not rows:
                    self._bottom("empty_page")
                    return
                yield from urls
                if older:  # 列表从新到旧：这一页已经有早于起点的条目，后面的页全是更早的，不再翻
                    self._bottom("before_history_from")
                    return
                continue
            urls = self._extract_detail_urls(page)
            self._note_first_page(len(urls))
            logger.info(f"  提取到 {len(urls)} 条详情页链接")
            if not urls:  # 这一页一条都没有：列表到头了（或页面改版）；不再往后翻，再翻只会得到更多空页或 404
                self._bottom("empty_page")
                return
            yield from urls

    def _dated_rows(self, page) -> list[tuple]:
        """列表的每一行：(详情页链接, 行里写的日期 YYYY-MM-DD，没有为空)。站点配置 list_row_selector 选行。每一行都有去处（M39-R9）：
        有链接的交出链接（别站的、不采的子栏由读取方记跳过）；这一页上第二次出现的同一个网址交出 EntrySkipped（duplicate_article）；
        行里找不到链接的交出 ItemUnreadable（no_link，读不到，不算跳过），不许在这里悄悄丢掉。"""
        rows, seen = [], set()
        for number, row in enumerate(page.css(self.site_cfg["list_row_selector"])):
            links = [a for a in row.css("a") if a.attrib.get("href")]
            if not links:
                rows.append((ItemUnreadable(f"{self.start_url}#第{(self.page or 0) + 1}页第{number + 1}条", "no_link"), ""))
                continue
            full = urljoin(self.start_url, links[0].attrib["href"])
            found = re.search(r"\d{4}-\d{2}-\d{2}", row.get_all_text(strip=True) or "")
            day = found.group(0) if found else ""
            rows.append((EntrySkipped(full, "duplicate_article") if full in seen else full, day))
            seen.add(full)
        return rows

    @abstractmethod
    def _iter_list_pages(self):
        """子类实现：逐页 yield scrapling page 对象。"""

    def _extract_detail_urls(self, page) -> list[str]:
        """
        通用实现：用 list_item_selector 从列表页提取详情页链接。
        子类可覆盖以实现自定义提取逻辑。
        """
        if self.site_cfg.get("list_urls"):  # 站点自己认列表上的详情网址（登记平台的链接是脚本，编号在 id 属性里）
            return self.site_cfg["list_urls"](page, self.start_url)
        selector = self.site_cfg.get("list_item_selector", "")
        if not selector:
            return []

        base_url = self.start_url

        urls = []
        seen = set()
        for a in page.css(selector):
            href = a.attrib.get("href", "")
            if not href:
                continue
            # urljoin handles absolute, root-relative, and ../relative paths correctly
            full = urljoin(base_url, href)
            # 查询参数可能包含记录编号；保留完整 URL，避免把不同记录合并。
            dedup_key = full
            if dedup_key not in seen:
                seen.add(dedup_key)
                urls.append(full)
        return urls

    def _fetch(self, url: str):
        """在独立线程里调用 fetch_page，避免 asyncio 冲突。限速在 fetch_page 里等。"""
        transport.note_list()  # 列表页请求（回执的 list_requests）
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(
                fetch_page,
                url=url,
                wait_selector=self.wait_sel,
                disable_resources=self.disable_resources,
                solve_cloudflare=self.solve_cloudflare,
                use_simple_fetch=self.use_simple_fetch,
            ).result()


# ===================================================================
#  子类：url_pattern
# ===================================================================

class UrlPatternDriver(BasePaginationDriver):
    """
    翻页 URL 按规律生成，提前算出所有列表页 URL，逐一抓取。

    支持两种子模式（通过 pagination.subtype 区分）：
    - path（默认）: URL 路径拼接，如 index.html / index_1.html
      参数: first_page, other_pages（含 {n} 占位符）
    - query_param: query string 翻页，如 ?page=0 / ?page=1
      参数: param（参数名，默认 "page"），start（起始值，默认 0）
    """

    reports_bottom_reason = True  # 列表到头的四种情形都在这一路里（M43-R2）

    def resume_at(self, page: int, page_url: str | None = None) -> bool:
        self._from_page = page  # 翻页网址按规律生成，第 page 页的网址直接算得出
        return True

    def _iter_list_pages(self):
        pagination = self.site_cfg.get("pagination", {})
        subtype = pagination.get("subtype", "path")

        if subtype == "query_param":
            param = pagination.get("param", "page")
            start = pagination.get("start", 0)
            urls = [
                f"{self.start_url}?{param}={start + n}"
                for n in range(self.max_pages)
            ]
        else:
            first_page = pagination.get("first_page", "index.html")
            other_pages = pagination.get("other_pages", "index_{n}.html")
            base = self.start_url.rsplit("/", 1)[0] + "/"
            urls = [base + first_page] + [
                base + other_pages.replace("{n}", str(n))
                for n in range(1, self.max_pages)
            ]

        for number, url in enumerate(urls):
            if number < self._from_page:  # 续读：不取前面的列表页
                continue
            logger.info(f"[列表页] {url}")
            try:
                page_data = self._fetch(url)
            except RuntimeError as exc:
                # 站点配置 last_page_404：翻过最后一页时站点回 404，是列表到头了（第 1 页 404 仍是失败）
                if number and pagination.get("last_page_404") and str(exc).startswith("HTTP 404"):
                    logger.info(f"  第 {number + 1} 页 404：列表到头了")
                    self._bottom("last_page_404")
                    return
                raise
            self.page = number
            total_of = self.site_cfg.get("list_total")  # 站点配置给了读总数的函数：每页都读，翻到最后一页就停
            if total_of:
                self.total = total_of(page_data["page"]) or self.total
            yield page_data["page"]
            size = self.site_cfg.get("page_size")
            if total_of and self.total and size and (number + 1) * size >= self.total:
                return
        self._bottom("max_pages")  # 翻满了站点配置的页数上限，一直没遇到别的到头情形


# ===================================================================
#  子类：css_next_btn
# ===================================================================

class CssNextBtnDriver(BasePaginationDriver):
    """
    翻页靠找下一页按钮的 href，静态 HTML，无 JS 交互。
    参数来自 site_cfg["pagination"]: selector
    """

    def resume_at(self, page: int, page_url: str | None = None) -> bool:
        if page and not page_url:  # 下一页的网址要翻到才知道：没记下这一页的网址就做不到直接取
            return False
        self._from_page, self._from_url = page, page_url
        return True

    def _iter_list_pages(self):
        pagination = self.site_cfg.get("pagination", {})
        next_selector = pagination.get("selector", "")
        current_url = self._from_url or self.start_url
        page_count = self._from_page

        while current_url and page_count < self.max_pages:
            logger.info(f"[列表页 {page_count + 1}] {current_url}")
            page_data = self._fetch(current_url)
            page = page_data["page"]
            self.page, self.page_url = page_count, current_url
            yield page

            next_btns = page.css(next_selector) if next_selector else []
            next_href = next_btns[0].attrib.get("href", "") if next_btns else ""
            current_url = urljoin(current_url, next_href) if next_href else None
            page_count += 1


# ===================================================================
#  子类：js_click
# ===================================================================

class JsClickDriver(BasePaginationDriver):
    """
    翻页靠 Playwright 点击按钮，JS 动态渲染。
    浏览器实例跨多个列表页复用，生命周期与前两种根本不同。

    翻一页、交一页：iter_detail_urls / iter_table_data 是 generator，调用方读满了不再要，
    浏览器就不再翻下一页（站点配置的 max_pages 可能是 200，不能先全翻完再交）。
    """

    def _iter_list_pages(self):
        raise NotImplementedError

    def resume_at(self, page: int, page_url: str | None = None) -> bool:
        self._from_page = page  # 打开栏目页后用分页控件的“到第 N 页”直接跳过去（_jump_to），不从第 1 页点
        return True

    def iter_detail_urls(self):
        """逐页产出详情页链接：翻到哪一页，就先交那一页的链接。"""
        for page_urls in self._stream(self._playwright_crawl):
            self._note_first_page(self._first_page_entries or len(page_urls))
            yield from page_urls

    def iter_table_data(self):
        """表格直提模式：翻到哪一页，就先交那一页的各张表（parsed dict 列表）。"""
        yield from self._stream(self._playwright_crawl_tables)

    def _stream(self, crawl):
        """浏览器在独立线程里跑（避免 asyncio 冲突）：crawl(emit) 每翻到一页调一次 emit(这一页的内容)。
        这里把每一页交给调用方；调用方来要下一页，浏览器才翻下一页。调用方不再要了（读满、出错），
        emit 返回 False，crawl 收工并关掉浏览器。"""
        pages, go = queue.Queue(), queue.Queue()

        def emit(page_items):
            pages.put(("page", page_items))
            return go.get()  # 等调用方：True = 再来一页，False = 不要了

        def work():
            try:
                crawl(emit)
                pages.put(("done", None))
            except BaseException as exc:  # noqa: BLE001 -- 连预算用完的 Stop 也带回调用方线程处理
                pages.put(("error", exc))

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        try:
            while True:
                kind, value = pages.get()
                if kind == "error":
                    raise value
                if kind == "done":
                    return
                yield value
                go.put(True)
        finally:
            go.put(False)
            worker.join()

    def _open(self, pw_page) -> None:
        """打开栏目页：先挂上列表数据响应的状态码记录，再打开（记一次列表请求和它的状态码；CDE 先回的 202 挑战页记成 202）。"""
        self._watch_responses(pw_page)
        transport.note_list()
        open_list_page(pw_page, self.start_url)

    @staticmethod
    def _watch_responses(pw_page) -> None:
        """页面翻页、跳页后收到的列表数据（xhr / fetch 响应）都记状态码；图片、脚本、样式等静态资源不记。"""
        def seen(response):
            if response.request.resource_type in ("xhr", "fetch"):
                transport.note_status(response.status)

        pw_page.on("response", seen)

    def _turn(self, next_btn) -> None:
        """点“下一页”：先等限速、记一次列表请求。"""
        transport.wait(self.start_url)
        transport.note_list()
        next_btn.click()

    @staticmethod
    def _links_of(pw_page, link_selector: str) -> str:
        """这一页列表上全部链接（按顺序，换行连起来）：翻页前记下，翻页后拿来比。"""
        return "\n".join(el.get_attribute("href") or "" for el in pw_page.query_selector_all(link_selector))

    @staticmethod
    def _wait_new_list(pw_page, link_selector: str, old_links: str) -> None:
        """翻页或跳页以后，等列表换成新的一页（这一页的链接和翻页前不一样）；等不到就是没翻成，不能当作读到了新的一页。
        比整页的链接、不只比第一条（12-02 化学药品目录集）：列表排序有并列，相邻两页会出现同一条；每页 70 条以下翻几十页就在
        这里等满 10 秒停下，推断是新一页的第一条恰好和上一页的第一条相同。整页都没变才算没翻成。"""
        if not old_links:
            pw_page.wait_for_timeout(3000)
            return
        try:
            pw_page.wait_for_function(
                """([selector, old]) => {
                    const els = document.querySelectorAll(selector);
                    return els.length > 0 && Array.from(els, el => el.getAttribute('href') || '').join('\\n') !== old;
                }""",
                arg=[link_selector, old_links],
                timeout=10000,
            )
        except Exception as exc:
            raise RuntimeError("JS翻页未确认新列表，停止本轮采集") from exc

    def _jump_to(self, pw_page, link_selector: str, target: int) -> int:
        """续读：用分页控件的“到第 N 页”直接跳到列表第 target 页（从 0 数），不从第 1 页点过去；返回现在在第几页（从 0 数）。
        控件上没有“到第 N 页”的输入框（没找到分页控件）才一页页点过去，那是老办法，多发 target 次请求。"""
        def first_link():
            return self._links_of(pw_page, link_selector)

        old = first_link()
        transport.wait(self.start_url)
        transport.note_list()
        try:
            self._jump(pw_page, target + 1)
        except RuntimeError:
            logger.warning(f"[列表页] 没有“到第 N 页”的控件，从第 1 页点到第 {target + 1} 页")
            for _ in range(target):
                old = first_link()
                next_btn = pw_page.query_selector(self.site_cfg.get("pagination", {}).get("next_btn_selector", ""))
                if not next_btn:
                    raise RuntimeError("续读时点不到下一页") from None
                self._turn(next_btn)
                self._wait_new_list(pw_page, link_selector, old)
            return target
        self._wait_new_list(pw_page, link_selector, old)
        return target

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

    def _playwright_crawl(self, emit) -> None:
        """在独立线程里运行 Playwright，每翻到一页就 emit(这一页的详情页链接)。"""
        from playwright.sync_api import sync_playwright

        pagination = self.site_cfg.get("pagination", {})
        next_btn_selector = pagination.get("next_btn_selector", "")
        item_link_selector = self.site_cfg.get("list_item_selector", "")
        parsed = urlparse(self.start_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        ua = DEFAULT_HEADERS["User-Agent"]

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled", *transport.site_only(self.start_url)],
            )
            ctx = None
            try:
                ctx = browser.new_context(user_agent=ua, locale="zh-CN")
                pw_page = ctx.new_page()
                transport.wait(self.start_url)  # 打开列表页、点下一页之前都等一下这个站点的限速
                self._open(pw_page)
                if self.wait_sel:
                    pw_page.wait_for_selector(self.wait_sel, timeout=15000)
                self.total = self._read_total(pw_page)
                self._select_page_size(pw_page, item_link_selector)  # 站点配置 select_page_size：先选每页条数，再跳页（续读位置的页码按它算）
                self.last_page = self._read_last_page(pw_page)
                self._check_pager(self.size_override or self.site_cfg.get("page_size"))

                page_count = self._jump_to(pw_page, item_link_selector, self._from_page) if self._from_page else 0
                while page_count < self.max_pages:
                    logger.info(f"[列表页 {page_count + 1}] 当前URL: {pw_page.url}")

                    page_urls = self._page_links(pw_page, item_link_selector, origin, page_count)
                    logger.info(f"  提取到 {len(page_urls)} 条详情页链接")
                    if not page_urls:  # 这一页一条都没有：列表到头了（或页面改版），不再翻
                        break
                    self.page = page_count
                    if self._pages_listed == 0:  # 第 1 页的行数数列表条目元素（条目选择器 / wait_selector，含链到别站的），不数匹配 list_item_selector 的链接
                        self._first_page_entries = self._count_entries(pw_page)
                    if not emit(page_urls):  # 调用方读满了，不再翻
                        break

                    # 配置范围内的最后一页已取得，不再请求范围外的下一页。
                    if page_count + 1 >= self.max_pages:
                        break
                    next_btn = pw_page.query_selector(next_btn_selector)
                    if not next_btn:
                        logger.info(f"没有下一页（next_btn_selector={next_btn_selector!r}），翻页结束")
                        break

                    old_links = self._links_of(pw_page, item_link_selector)
                    self._turn(next_btn)

                    self._wait_new_list(pw_page, item_link_selector, old_links)  # 等列表换成新的一页（和跳页后同一个等法）

                    page_count += 1

            finally:
                try:
                    if ctx is not None:
                        ctx.close()
                finally:
                    browser.close()

    _ENTRIES_JS = """([entry, link]) => [...document.querySelectorAll(entry)].map(e => ({
        m: [...e.querySelectorAll(link)].map(a => a.getAttribute('href') || ''),
        l: [...e.querySelectorAll('a[href]')].map(a => a.getAttribute('href') || '')}))"""

    def _page_links(self, pw_page, link_selector: str, origin: str, page_count: int) -> list:
        """这一页交给读取方的条目：配了条目选择器的站点每个条目都有去处（_page_entries）；没配的（或页面上一个条目元素都没有）
        只取匹配 list_item_selector 的链接（同一个网址只交一次）。"""
        items = self._page_entries(pw_page, link_selector, page_count)
        if items is not None:
            return items
        hrefs = []
        for a in pw_page.query_selector_all(link_selector):
            href = a.get_attribute("href") or ""
            if href and href not in hrefs:
                hrefs.append(href)
        return [(origin + h if h.startswith("/") else h) for h in hrefs]

    def _count_entries(self, pw_page):
        """第 1 页列了几个条目：配了条目选择器的数它选出来的元素；没配的数 wait_selector 选的条目元素（含链到别站的）；都没有是 None。"""
        selector = self.site_cfg.get("entry_selector") or self.wait_sel
        return (len(pw_page.query_selector_all(selector)) or None) if selector else None

    def _page_entries(self, pw_page, link_selector: str, page_count: int):
        """列表上的每个条目都要有去处（M39-R9）：站点配置 entry_selector（条目元素，cde 是 div.news_item，cde_zdyz 是表格的行）选出这一页
        的条目，每个条目交出一项：
          条目里有链接样式认识的（匹配 list_item_selector）：交出网址，读取方去读；这一页上第二次出现的同一个网址交出 EntrySkipped（duplicate_article）；
          没有认识的、有别的链接：主机不是本站的，交出网址（读取方记 off_site_link 跳过，不打开）；本站的是链接样式不认识，交出
            ItemUnreadable（unknown_link_style，读不到，占容差，不算跳过）；
          条目里一个链接都没有：交出 ItemUnreadable（no_link，读不到）。
        这一页上一个条目元素都没有（页面改版、没配）返回 None，调用方照老办法只取匹配的链接。"""
        if not self.site_cfg.get("entry_selector"):
            return None
        found = pw_page.evaluate(self._ENTRIES_JS, [self.site_cfg["entry_selector"], link_selector])
        if not found:
            return None
        items, seen = [], set()
        for number, entry in enumerate(found):
            matched = list(dict.fromkeys(href for href in entry["m"] if href))  # 同一个条目里同一个网址的几个链接（标题、"更多"）算一个
            if matched:
                for href in matched:
                    url = urljoin(self.start_url, href)
                    items.append(EntrySkipped(url, "duplicate_article") if url in seen else url)
                    seen.add(url)
                continue
            links = [href for href in entry["l"] if href and not href.startswith(("#", "javascript:"))]
            if not links:
                items.append(ItemUnreadable(f"{self.start_url}#第{page_count + 1}页第{number + 1}条", "no_link"))
                continue
            url = urljoin(self.start_url, links[0])
            items.append(url if not same_site(self.site_cfg.get("url_pattern"), url) else ItemUnreadable(url, "unknown_link_style"))
        return items

    def _select_page_size(self, pw_page, link_selector: str) -> None:
        """站点配置 select_page_size（如 cde 的 "50"）：先用分页控件的“每页条数”下拉（.layui-laypage-limits select）选这个数，
        等列表换成这么多条再往下读；不配就不动（默认每页 10 条）。跳页、续读位置里的页码都是按选定的每页条数算的，所以必须在跳页之前。
        和 fetch/json_list.py 选每页条数是同一个控件、同一个选择器。数的是列表条目元素（站点配置 wait_selector，如 cde 的 div.news_item），
        不是匹配 list_item_selector 的链接（有的条目链到别站，不匹配）；没有 wait_selector 才数链接。选前页面已经有 min(选定条数, 总数)
        条（总数不到一页）就不用等；选了以后条目数没到 min(选定条数, 总数) 就是没刷新，当失败。"""
        size = str(self.size_override) if self.size_override else self.site_cfg.get("select_page_size")
        if not size:
            return
        counted = self.wait_sel or link_selector
        expected = min(int(size), self.total) if self.total else 0
        already = bool(expected) and len(pw_page.query_selector_all(counted)) >= expected
        transport.wait(self.start_url)
        transport.note_list()
        self._pager(pw_page, ".layui-laypage-limits select").select_option(size)
        if already:
            return
        if not expected:
            pw_page.wait_for_timeout(3000)
            return
        safe = counted.replace("'", "\\'")
        try:
            pw_page.wait_for_function(f"() => document.querySelectorAll('{safe}').length >= {expected}", timeout=10000)
        except Exception as exc:
            transport.note_error()
            raise RuntimeError(f"选每页 {size} 条后列表没有刷新") from exc

    @staticmethod
    def _read_last_page(pw_page):
        """分页控件上显示的最后一页：当前显示的分页控件里各页码按钮（data-page）的最大值；取不到是 None（取不到就不判 pager_capped）。只读页面。"""
        try:
            numbers = [(el.get_attribute("data-page") or "") for el in pw_page.query_selector_all(".layui-laypage a[data-page]")
                       if el.is_visible()]
        except Exception:  # noqa: BLE001 -- 没有分页控件、页面替身没有这个方法：取不到
            return None
        pages = [int(number) for number in numbers if number.isdigit()]
        return max(pages) if pages else None

    def _check_pager(self, per_page) -> None:
        """翻页器有上限（M39）：总数 ÷ 每页条数（向上取整）比控件上显示的最后一页多，后面的翻不到，不许悄悄只采翻得到的那部分：
        失败，错误码 pager_capped，原话带总数、每页条数、翻得到的最后一页。总数、每页条数、最后一页缺任何一个都不判。"""
        total, last = self.total, self.last_page
        if total and per_page and last and -(-total // per_page) > last:
            raise FabricError("pager_capped", "pager_capped " + json.dumps(
                {"total": total, "page_size": per_page, "last_page": last}))

    def _read_total(self, pw_page):
        """分页控件上的“共 N 条”（站点配置 total_selector 指的元素，如 layui 的 .layui-laypage）→ 站上总条数。先看控件里
        放总数的 .layui-laypage-count 元素，没有它再看整个控件的文字。没配、控件没出来、没有“共 N 条”都是 None。只读页面，不点、不翻。"""
        selector = self.site_cfg.get("total_selector")
        if not selector:
            return None
        try:
            pw_page.wait_for_selector(selector, state="visible", timeout=5000)
        except Exception:  # noqa: BLE001 -- 没有分页控件：不知道总数，读取照常
            return None
        for where in (".layui-laypage-count", selector):
            for el in pw_page.query_selector_all(where):
                found = re.search(r"共\s*([\d,]+)\s*条", el.inner_text() or "") if el.is_visible() else None
                if found:
                    return int(found.group(1).replace(",", ""))
        return None

    # ── 表格直提模式 ────────────────────────────────────────────────

    def _playwright_crawl_tables(self, emit) -> None:
        """在独立线程里运行 Playwright，每翻到一页就 emit(这一页提取出的 parsed dict 列表)。"""
        from playwright.sync_api import sync_playwright

        pagination = self.site_cfg.get("pagination", {})
        next_btn_selector = pagination.get("next_btn_selector", "")
        ua = DEFAULT_HEADERS["User-Agent"]

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled", *transport.site_only(self.start_url)],
            )
            ctx = None
            try:
                ctx = browser.new_context(user_agent=ua, locale="zh-CN")
                pw_page = ctx.new_page()
                transport.wait(self.start_url)  # 打开列表页、点下一页之前都等一下这个站点的限速
                self._open(pw_page)
                if self.wait_sel:
                    pw_page.wait_for_selector(self.wait_sel, timeout=30000)

                page_count = 0
                while page_count < self.max_pages:
                    logger.info(f"[表格页 {page_count + 1}] 当前URL: {pw_page.url}")

                    page_parsed = self._tables_on_page(pw_page, page_count)

                    if not page_parsed:
                        logger.warning("  未找到有数据的表格")
                        break
                    logger.info(f"  提取到 {len(page_parsed)} 张表格")
                    if not emit(page_parsed):  # 调用方读满了，不再翻
                        break

                    # 配置范围内的最后一页已取得，不再请求范围外的下一页。
                    if page_count + 1 >= self.max_pages:
                        break
                    next_btn = pw_page.query_selector(next_btn_selector)
                    if not next_btn:
                        logger.info("没有下一页，翻页结束")
                        break

                    # 翻页等待：记录第一条数据行文本，点击后等待变化
                    first_row = pw_page.query_selector("table:not(.detail_table) tbody tr:first-child")
                    old_text = first_row.inner_text() if first_row else ""
                    self._turn(next_btn)

                    if old_text:
                        try:
                            safe_old = json.dumps(old_text)
                            pw_page.wait_for_function(
                                f"""() => {{
                                    const rows = document.querySelectorAll('table:not(.detail_table) tbody tr');
                                    return rows.length > 0 && rows[0].innerText !== {safe_old};
                                }}""",
                                timeout=10000,
                            )
                        except Exception as exc:
                            raise RuntimeError("JS翻页未确认新表格，停止本轮采集") from exc
                    else:
                        pw_page.wait_for_timeout(3000)

                    page_count += 1

            finally:
                try:
                    if ctx is not None:
                        ctx.close()
                finally:
                    browser.close()

    def _tables_on_page(self, pw_page, page_count: int) -> list[dict]:
        """当前页面上有数据的各张表，每张提成一份 parsed dict（page_count 从 0 数起）。"""
        page_title = pw_page.title() or ""
        active_tab = pw_page.query_selector("li.is_active")
        tab_title = active_tab.inner_text().strip() if active_tab else ""

        # 遍历页面上所有 table，取有数据的（排除 detail_table 等非数据表）
        all_tables = pw_page.query_selector_all("table")
        page_parsed = []

        for table_el in all_tables:
            # 跳过明确不是数据表的 table
            cls = (table_el.get_attribute("class") or "").lower()
            if "detail_table" in cls:
                continue

            rows_data = self._extract_table_rows(table_el)
            if not rows_data or len(rows_data) < 2:
                continue

            md_table = _rows_to_markdown(rows_data)
            if not md_table:
                continue

            doc_title = tab_title or page_title or self.profile.get("name", "")
            if "受理号" in rows_data[0]:  # 一行一条记录的表，见 _table_rows
                page_parsed.extend(self._table_rows(doc_title, rows_data))
                continue
            if page_count > 0:
                doc_title = f"{doc_title} - 第{page_count + 1}页"

            # 表格页没有自己的发布日期：取表里最新的一个日期（CDE 受理品种表的“承办日期”列）作为这一页的日期
            latest = max((c for row in rows_data for c in row if re.fullmatch(r"\d{4}-\d{2}-\d{2}", c)), default="")
            parsed = {
                "uuid": make_uuid(f"{self.start_url}#page{page_count + 1}"),
                "title": doc_title,
                "publish_date": latest,
                "markdown": f"# {doc_title}\n\n{md_table}",
                "structured_data": {
                    "title": doc_title,
                    "publish_date": latest,
                    "category": "",
                    "summary": "",
                },
                "parse_method": "table_extract",
                "attachment_links": [],
                "source_url": self.start_url,
                "source_site": self.site_key,
            }
            page_parsed.append(parsed)
        return page_parsed

    def _table_rows(self, table_title: str, rows_data: list[list[str]]) -> list[dict]:
        """有“受理号”列的表（CDE 信息公开的受理品种、默示许可）：一行一条记录，身份是受理号。
        以前一页一条（“临床试验默示许可 - 第10页”）：新数据进来整页后移，同一条记录的每个版本是另一批行，第几页这个身份
        对不上任何一份文件。“序号”列随翻页变，不进记录；日期取这一行里的日期格（受理品种表的承办日期；默示许可表没有）。"""
        key_name, unstable = "受理号", {"序号"}  # 记录身份列；每次翻页都会变、不进记录的列
        header, out = rows_data[0], []
        key = header.index(key_name)
        for row in rows_data[1:]:
            fields = {name: (row[i] if i < len(row) else "") for i, name in enumerate(header)
                      if name and name not in unstable}
            acceptance = fields.get(key_name, "")
            if not acceptance or key >= len(row):
                continue
            name = fields.get("药品名称", "")
            title = f"{table_title}：{name}（{acceptance}）" if name else f"{table_title}：{acceptance}"
            date = next((v for v in fields.values() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)), "")
            body = "\n".join(f"{k}：{v}" for k, v in fields.items() if v)
            out.append({
                "uuid": make_uuid(f"{self.start_url}#{acceptance}"),
                "title": title,
                "publish_date": date,
                "markdown": f"# {title}\n\n{body}",
                "structured_data": {"title": title, "publish_date": date, "category": table_title, "summary": "",
                                    "fields": fields},
                "parse_method": "table_row",
                "attachment_links": [],
                "source_url": self.start_url,
                "source_site": self.site_key,
            })
        return out

    @staticmethod
    def _extract_table_rows(table_el) -> list[list[str]]:
        """从 HTML table 元素提取表头和数据行为 list[list[str]]。"""
        rows = []

        thead = table_el.query_selector("thead")
        if thead:
            for tr in thead.query_selector_all("tr"):
                cells = [td.inner_text().strip() for td in tr.query_selector_all("td, th")]
                if cells:
                    rows.append(cells)

        tbody = table_el.query_selector("tbody")
        if tbody:
            for tr in tbody.query_selector_all("tr"):
                cells = [td.inner_text().strip() for td in tr.query_selector_all("td")]
                if cells and any(c for c in cells):
                    rows.append(cells)

        return rows


# ===================================================================
#  工厂函数
# ===================================================================

_DRIVER_MAP = {
    "url_pattern": UrlPatternDriver,
    "css_next_btn": CssNextBtnDriver,
    "js_click": JsClickDriver,
}


def make_driver(site_key: str, profile: dict, start_url: str) -> BasePaginationDriver:
    """
    根据站点配置的 pagination.type 实例化对应的翻页驱动。
    新增翻页类型：继承 BasePaginationDriver，在 _DRIVER_MAP 里注册即可。
    """
    pagination_type = profile.get("pagination", {}).get("type", "url_pattern")
    if pagination_type == "json_list":  # 列表数据直读（fetch/json_list.py 依赖本模块，这里才导入）
        from fetch.json_list import JsonListDriver
        return JsonListDriver(site_key, profile, start_url)
    driver_cls = _DRIVER_MAP.get(pagination_type)
    if driver_cls is None:
        raise ValueError(
            f"未知的翻页类型: {pagination_type!r}，"
            f"可用类型: {list(_DRIVER_MAP.keys())}"
        )
    return driver_cls(site_key, profile, start_url)
