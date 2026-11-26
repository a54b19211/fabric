"""M36：续读从记下的位置直接接着读——网址规律翻页、点"下一页"翻页（跳页）、openFDA 的 Link、旧格式的续读位置，
ops/read_leg.py 的 FABRIC_DB 拒绝和 --at 换算，浏览器翻页的状态码，分页控件上的总数。

不连库、不联网：翻页、页面、浏览器、接口响应都换成替身。名字里带 resume 的是"从深位置续读不重放"这一类。"""

import json
import sys
import types
from contextlib import contextmanager
from itertools import islice
from types import SimpleNamespace

import httpx
import pytest

from fetch import pagination, rate, site_crawler, transport
from fetch.extractors.fda import _openfda_base
from fetch.pagination import make_driver
from fetch.sources import read_public
from ops import read_leg
from store.record_models import FetchContinuation, FetchRequest

CHICTR = "https://www.chictr.org.cn/searchproj.html"
ZDYZ = "https://www.cde.org.cn/zdyz/listpage/9cd8db3b7530c6fa0c86485e563f93c7"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    transport.reset_sent()


def cursor(**fields):
    return FetchContinuation(cursor=json.dumps({"a": 0, "p": 0, **fields}), read_count=fields.get("i", 0))


# ---- 网址规律翻页（chictr：?page=N，一页两行，每行一个详情页加一个附件） ----------------------------------------


class _A:
    def __init__(self, href):
        self.attrib = {"href": href}


class _ListPage:
    def __init__(self, url):
        number = url.rsplit("=", 1)[1]
        self.links = [_A(f"/showproj.html?proj={number}{row}") for row in range(2)]

    def css(self, selector):
        return self.links


@pytest.fixture
def chictr(monkeypatch, tmp_path):
    seen = {"lists": []}

    def list_page(url, **kwargs):
        seen["lists"].append(url)
        return {"page": _ListPage(url)}

    def detail(url, **kwargs):
        transport.wait(url)
        transport.note_status(200)
        return {"page": SimpleNamespace(status=200, html_content="<html></html>"), "url": url, "uuid": "u",
                "timestamp": "t", "cookies": []}

    def route(page_data, site_key=None):
        return {"uuid": "u", "title": "标题", "publish_date": "2026-11-01", "markdown": "# 标题\n\n正文。",
                "parse_method": "css_extract", "attachment_links": [{"url": page_data["url"] + "&f=1", "name": "附件"}],
                "extra": {}, "source_url": page_data["url"], "source_site": site_key}

    def download(pdf_url, parent_uuid="", source_site="", cookies=None, store_as="", proxy=None):
        path = tmp_path / "att.doc"
        path.write_bytes(b"\xd0\xcf\x11\xe0 synthetic")
        return {"uuid": "f", "local_path": str(path), "source_url": pdf_url, "file_ext": ".doc", "skipped": False,
                "file_name": ""}

    monkeypatch.setitem(site_crawler.SITE_PROFILES["chictr"], "max_pages", 200)
    monkeypatch.setattr(pagination, "fetch_page", list_page)
    monkeypatch.setattr(site_crawler, "fetch_page", detail)
    monkeypatch.setattr(site_crawler, "route_webpage", route)
    monkeypatch.setattr(site_crawler, "download_pdf", download)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")
    return seen


def read_chictr(continuation, records=4):
    return read_public(FetchRequest(source_id="chictr", query=CHICTR, max_records=records, continuation=continuation))


@pytest.mark.parametrize("page", [5, 150])
def test_resume_url_pattern_list_takes_the_recorded_page_and_not_the_pages_before_it(chictr, page):
    got = read_chictr(cursor(i=page * 2, page=page, row=1))
    # 记下的那一页（?page= 从 1 数）的开头读起：本页两行各一个页面加一个附件，额度用完就停在下一页的第一行
    assert chictr["lists"] == [f"{CHICTR}?page={page + 1}", f"{CHICTR}?page={page + 2}"]
    assert got["list_requests"] == 2 and got["stop_reason"] == "record_budget"
    assert json.loads(got["next_continuation"]["cursor"])["page"] == page + 1
    assert json.loads(got["next_continuation"]["cursor"])["row"] == 0


def test_resume_cursor_keeps_the_old_keys_and_adds_the_page_and_the_row(chictr):
    got = read_chictr(None, records=3)  # 第一段（没有续读位置）：第 1 页读两行，额度在第 2 行的附件上用完
    new = json.loads(got["next_continuation"]["cursor"])
    assert {"i", "a", "p", "page", "row"} <= set(new) and (new["page"], new["row"]) == (0, 1)
    assert (new["i"], new["a"], new["p"]) == (1, 0, 1)  # 旧的几项照旧：第 2 个详情页的页面版本已存、下一个是它的第 1 个附件


def test_resume_from_an_old_format_cursor_replays_once_and_gives_the_new_format_back(chictr):
    got = read_chictr(cursor(i=3), records=2)  # 只有 i（老格式）：从第 1 页重放，丢掉前 3 个条目
    assert chictr["lists"][:2] == [f"{CHICTR}?page=1", f"{CHICTR}?page=2"] and got["list_requests"] == 3
    new = json.loads(got["next_continuation"]["cursor"])
    assert (new["page"], new["row"]) == (2, 0) and new["i"] == 4  # 之后给出的位置是新格式：第 3 页的第 1 行


def test_resume_cursor_with_a_page_start_a_driver_cannot_jump_to_is_replayed(monkeypatch, chictr):
    monkeypatch.setattr(pagination.UrlPatternDriver, "resume_at", lambda self, page, url=None: False)
    read_chictr(cursor(i=2, page=5, row=0), records=2)
    assert chictr["lists"][0] == f"{CHICTR}?page=1"  # 做不到直接取那一页的驱动：照老办法重放


# ---- 点"下一页"翻页（cde_zdyz）：用分页控件的"到第 N 页"跳 ------------------------------------------------------


LINK_SELECTOR = "tbody a[href*='domesticinfopage']"


class _Link:
    def __init__(self, number, row):
        self.href = f"/zdyz/domesticinfopage?zdyzIdCODE={number}-{row}"

    def get_attribute(self, name):
        return self.href


class _Text:
    def __init__(self, text):
        self.text = text

    def inner_text(self):
        return self.text

    def is_visible(self):
        return True


class _Button:
    def __init__(self, act):
        self.act = act

    def is_visible(self):
        return True

    def click(self):
        self.act()

    def fill(self, value):
        self.act(int(value))


class _Browser:
    """一个 layui 分页的列表页：每页两个链接，有"到第 N 页"输入框和跳转按钮、"下一页"按钮。"""
    url = ZDYZ

    def __init__(self, with_skip=True):
        self.number, self.pending, self.log, self.handlers, self.with_skip = 1, 1, [], [], with_skip

    def on(self, event, handler):
        self.handlers.append(handler)

    def goto(self, *args, **kwargs):
        self.log.append("goto")
        return SimpleNamespace(status=202)  # CDE 先回的脚本挑战页

    def wait_for_selector(self, *args, **kwargs):
        pass

    def wait_for_function(self, *args, **kwargs):
        pass

    def wait_for_timeout(self, *args):
        pass

    def _go(self, number=None):
        if number is None:
            self.log.append("next")
            self.number += 1
        else:
            self.pending = number

    def _jump(self):
        self.log.append(f"jump:{self.pending}")
        self.number = self.pending

    def query_selector_all(self, selector):
        table = {LINK_SELECTOR: lambda: [_Link(self.number, row) for row in range(2)],
                 ".layui-laypage-count": lambda: [_Text("共 655 条")],
                 ".layui-laypage": lambda: [_Text("上一页 1 2 共 655 条")],
                 ".layui-laypage .layui-laypage-skip input": lambda: [_Button(self._go)] if self.with_skip else [],
                 ".layui-laypage .layui-laypage-btn": lambda: [_Button(self._jump)] if self.with_skip else []}
        return table.get(selector, lambda: [])()

    def query_selector(self, selector):
        return _Button(self._go)


def install_browser(monkeypatch, page):
    closing_ = SimpleNamespace(new_context=lambda **kwargs: SimpleNamespace(new_page=lambda: page, close=lambda: None),
                               close=lambda: None)

    @contextmanager
    def sync_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: closing_))

    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)


def zdyz_urls(monkeypatch, page, at_page, count=2):
    install_browser(monkeypatch, page)
    driver = make_driver("cde_zdyz", site_crawler.SITE_PROFILES["cde_zdyz"], ZDYZ)
    assert driver.resume_at(at_page)
    stream = driver.iter_detail_urls()
    try:
        return driver, list(islice(stream, count))
    finally:
        stream.close()


@pytest.mark.parametrize("target", [5, 60])
def test_resume_click_list_jumps_to_the_recorded_page_instead_of_clicking_through(monkeypatch, target):
    page = _Browser()
    driver, urls = zdyz_urls(monkeypatch, page, target)
    assert page.log == ["goto", f"jump:{target + 1}"]  # 一次打开、一次跳页，没有点"下一页"
    assert urls[0].endswith(f"zdyzIdCODE={target + 1}-0") and driver.page == target
    assert driver.total == 655 and transport.SENT["list_requests"] == 2


def test_resume_click_list_without_a_jump_control_clicks_through_as_before(monkeypatch):
    page = _Browser(with_skip=False)
    _, urls = zdyz_urls(monkeypatch, page, 3)
    assert page.log == ["goto", "next", "next", "next"] and urls[0].endswith("zdyzIdCODE=4-0")


def test_browser_pages_count_the_list_data_responses_but_not_static_files_and_the_202_is_not_an_error(monkeypatch):
    page = _Browser()
    zdyz_urls(monkeypatch, page, 1)
    for kind, status in (("xhr", 200), ("fetch", 200), ("image", 200), ("script", 304), ("xhr", 500)):
        page.handlers[0](SimpleNamespace(status=status, request=SimpleNamespace(resource_type=kind)))
    assert transport.SENT["status"] == {"202": 1, "200": 2, "500": 1}  # 202 是打开栏目页那次响应，如实记


# ---- openFDA：续读位置记 Link 里 rel="next" 的地址 -----------------------------------------------------------


BASE = "https://api.fda.gov/drug/enforcement.json"


def record(number):
    return {"recall_number": f"D-{number:04d}-2026", "product_description": f"药 {number}", "report_date": "20260101",
            "reason_for_recall": "r", "classification": "Class II", "recalling_firm": "firm", "status": "Ongoing",
            "recall_initiation_date": "20251201", "openfda": {}}


@pytest.fixture
def openfda(monkeypatch):
    """每页 3 条，地址里的 page=N 是页号；每页的响应头 Link 指向下一页。"""
    asked = []

    def get(url, params=None, **kwargs):
        full = str(httpx.URL(url).copy_merge_params(params)) if params else url
        asked.append(full)
        number = int(full.split("page=")[1].split("&")[0]) if "page=" in full else 1
        headers = {"Link": f'<{BASE}?limit=100&sort=report_date%3Adesc&page={number + 1}>; rel="next"'}
        body = {"meta": {"results": {"total": 9999}}, "results": [record(number * 10 + k) for k in range(3)]}
        return httpx.Response(200, json=body, headers=headers, request=httpx.Request("GET", full))

    monkeypatch.setattr(_openfda_base.transport, "get", get)
    return asked


def read_fda(continuation, records=3):
    return read_public(FetchRequest(source_id="fda_api_enforcement", query="records", max_records=records,
                                    continuation=continuation))


def next_cursor(got):
    return json.loads(got["next_continuation"]["cursor"])


def test_resume_openfda_goes_to_the_recorded_next_link_and_sends_only_the_requests_it_needs(openfda):
    first = read_fda(None)  # 第一段：取第一页，额度满了，下一页不取
    assert len(openfda) == 1 and first["list_requests"] == 1 and first["stop_reason"] == "record_budget"
    link = next_cursor(first)["nx"]
    assert link.endswith("page=2") and next_cursor(first)["row"] == 0 and "api_key" not in link
    openfda.clear()
    second = read_fda(FetchContinuation(cursor=first["next_continuation"]["cursor"], read_count=3))
    assert openfda == [link] and second["list_requests"] == 1  # 只取记下的那一页，不重放第一页
    assert next_cursor(second)["nx"].endswith("page=3")


@pytest.mark.parametrize("depth", [3, 400])
def test_resume_openfda_request_count_does_not_grow_with_the_position(openfda, depth):
    link = f"{BASE}?limit=100&sort=report_date%3Adesc&page={depth}"
    got = read_fda(cursor(i=depth * 3, nx=link, row=0))
    assert openfda == [link] and got["list_requests"] == 1
    assert next_cursor(got)["nx"].endswith(f"page={depth + 1}")


def test_resume_openfda_old_format_cursor_replays_the_pages_once(openfda):
    got = read_fda(cursor(i=3))  # 老格式：从第一页重放，丢掉前 3 条
    assert len(openfda) == 2 and got["list_requests"] == 2
    assert next_cursor(got)["nx"].endswith("page=3") and next_cursor(got)["i"] == 6  # 之后是新格式


def test_resume_openfda_refuses_a_cursor_address_that_is_not_openfda():
    got = read_fda(cursor(i=3, nx="https://evil.example/x?page=2", row=0))
    assert got["error"]["code"] == "invalid_cursor" and got["records"] == []


# ---- ops/read_leg.py ---------------------------------------------------------------------------------------


def test_read_leg_without_fabric_db_refuses_before_touching_the_database(monkeypatch, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert read_leg.main(["cde_zdyz"]) == 2
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"error": "FABRIC_DB_required"}


def test_read_leg_turns_the_position_into_a_page_and_a_row(monkeypatch):
    assert read_leg.start_continuation("cde_zdyz", ZDYZ, 600) == {"i": 600, "a": 0, "p": 0, "page": 60, "row": 0}
    assert read_leg.start_continuation("cde_zdyz", ZDYZ, 605)["row"] == 5
    assert read_leg.start_continuation("cde_zdyz", ZDYZ, 0) is None
    cut = read_leg.start_continuation("fda_api_enforcement", "records", 300)
    assert cut["nx"].startswith(BASE + "?") and "skip=300" in cut["nx"] and "limit=100" in cut["nx"] and "api_key" not in cut["nx"]
    with pytest.raises(ValueError, match="25000"):
        read_leg.start_continuation("fda_api_enforcement", "records", 30000)
    with pytest.raises(ValueError, match="page_size"):
        read_leg.start_continuation("chictr", CHICTR, 10)


def test_read_leg_builds_a_by_record_request_only_for_sources_that_can_be_read_by_id():
    args = read_leg.parse(["nmpa", "--ids", "https://www.nmpa.gov.cn/a.html", "--records", "2"])
    request = read_leg.build_request(args)
    assert request.query == "by_url" and request.source_record_ids == ["https://www.nmpa.gov.cn/a.html"]
    with pytest.raises(ValueError, match="按记录号"):
        read_leg.build_request(read_leg.parse(["fda_api_enforcement", "--ids", "D-1"]))


# ---- 分页控件上的总数：.layui-laypage-count 优先 ------------------------------------------------------------


class _Pager:
    def __init__(self, table):
        self.table = table

    def wait_for_selector(self, selector, **kwargs):
        pass

    def query_selector_all(self, selector):
        return [_Text(text) for text in self.table.get(selector, [])]


@pytest.mark.parametrize(("table", "total"), [
    ({".layui-laypage-count": ["共 655 条"], ".layui-laypage": ["上一页 1 共 99 条"]}, 655),  # 优先看放总数的元素
    ({".layui-laypage": ["1 2 3 共 1,938 条 到第 页"]}, 1938),  # 没有它，退回整个控件的文字；允许千分位
    ({".layui-laypage-count": ["共 条"], ".layui-laypage": ["上一页 1"]}, None),
    ({}, None),
])
def test_the_total_comes_from_the_layui_count_element_first_and_the_whole_pager_second(table, total):
    profile = site_crawler.SITE_PROFILES["cde_zdyz"]
    assert make_driver("cde_zdyz", profile, ZDYZ)._read_total(_Pager(table)) == total
