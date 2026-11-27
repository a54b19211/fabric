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
    def __init__(self, url, rows):
        number = int(url.rsplit("=", 1)[1])
        self.links = [_A(f"/showproj.html?proj={proj}") for proj in rows[(number - 1) * 2:(number - 1) * 2 + 2]]

    def css(self, selector):
        return self.links


@pytest.fixture
def chictr(monkeypatch, tmp_path):
    seen = {"lists": [], "rows": list(range(1, 401))}  # 站上的列表：400 篇文章，一页两篇；测试里可以改 rows

    def list_page(url, **kwargs):
        seen["lists"].append(url)
        return {"page": _ListPage(url, seen["rows"])}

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


def proj(number):
    return f"https://www.chictr.org.cn/showproj.html?proj={number}"


def read_chictr(continuation, records=4):
    return read_public(FetchRequest(source_id="chictr", query=CHICTR, max_records=records, continuation=continuation))


@pytest.mark.parametrize("page", [5, 150])
def test_resume_url_pattern_list_takes_the_recorded_page_and_not_the_pages_before_it(chictr, page):
    got = read_chictr(cursor(i=page * 2, page=page, row=1))
    # 记下的那一页（?page= 从 1 数）的开头读起：本页两行各一个页面加一个附件，额度用完就停在下一页的第一行
    assert chictr["lists"] == [f"{CHICTR}?page={page + 1}", f"{CHICTR}?page={page + 2}"]
    assert got["list_requests"] == 2 and got["stop_reason"] == "record_budget"
    after = json.loads(got["next_continuation"]["cursor"])  # 本页两行都读完了：锚是本页最后一行，已读完 2 条
    assert (after["page"], after["row"], after["anchor"]) == (page, 2, proj(page * 2 + 2))


def test_resume_cursor_keeps_the_old_keys_and_adds_the_page_and_the_row(chictr):
    got = read_chictr(None, records=3)  # 第一段（没有续读位置）：第 1 页读两行，额度在第 2 行的附件上用完
    new = json.loads(got["next_continuation"]["cursor"])
    assert {"i", "a", "p", "page", "row"} <= set(new) and (new["page"], new["row"]) == (0, 1)
    assert (new["i"], new["a"], new["p"]) == (1, 0, 1)  # 旧的几项照旧：第 2 个详情页的页面版本已存、下一个是它的第 1 个附件


def test_resume_from_an_old_format_cursor_replays_once_and_gives_the_new_format_back(chictr):
    got = read_chictr(cursor(i=3), records=2)  # 只有 i（老格式）：从第 1 页重放，丢掉前 3 个条目
    assert chictr["lists"][:2] == [f"{CHICTR}?page=1", f"{CHICTR}?page=2"] and got["list_requests"] == 3
    new = json.loads(got["next_continuation"]["cursor"])
    assert (new["page"], new["row"]) == (1, 2) and new["i"] == 4  # 之后给出的位置是新格式，带锚：第 2 页读完 2 条
    assert new["anchor"] == proj(4)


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

    def evaluate(self, script, arg):  # 条目元素（站点配置 entry_selector）：每个链接一个条目，链接样式都认识（M39-R9）
        return [{"m": [link.href], "l": [link.href]} for link in (_Link(self.number, row) for row in range(2))]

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


# ---- 锚：从上次读完的那一条的下一条接着读 ------------------------------------------------------------------


def anchored(page, row, proj_number):
    return cursor(i=page * 2 + row, page=page, row=row, anchor=proj(proj_number))


def read_ids(got):
    """这一段读到的详情页（不含附件）的文章编号，按读的顺序。"""
    return [int(r.source_record_id.rsplit("=", 1)[1]) for r in got["records"] if "#attachment" not in r.source_record_id]


def test_resume_anchor_in_the_recorded_page_reads_from_the_row_after_it(chictr):
    got = read_chictr(anchored(9, 1, 19), records=2)  # 第 10 页（从 0 数的 9）两行是 19、20，锚是 19
    assert read_ids(got) == [20] and "resume_anchor_lost" not in got
    assert chictr["lists"] == [f"{CHICTR}?page=10", f"{CHICTR}?page=11"]  # 取记下的那一页，没有取它前面的页
    after = json.loads(got["next_continuation"]["cursor"])
    assert (after["page"], after["row"], after["anchor"]) == (9, 2, proj(20))  # 锚是这一段读完的最后一条


def test_resume_anchor_pushed_back_to_a_later_page_is_not_found_and_nothing_is_missed(chictr):
    chictr["rows"] = list(range(1001, 1006)) + chictr["rows"]  # 站上发了 5 篇新的：旧条目往后挤，锚 19 到了第 12 页
    got = read_chictr(anchored(9, 1, 19), records=8)
    assert got["resume_anchor_lost"] is True  # 记下的那一页和前一页都没有锚
    # 从记下的那一页的页首读起，一条一条往后读，没有跳过任何没读过的条目（读过的会重读：允许）
    assert read_ids(got) == chictr["rows"][18:22]
    assert [u.rsplit("=", 1)[1] for u in chictr["lists"][:5]] == ["10", "11", "9", "10", "10"]  # 找锚：记下的页、前一页，再回记下的页首


def test_resume_anchor_moved_forward_to_the_previous_page_is_found_there(chictr):
    del chictr["rows"][0:2]  # 站上撤了两篇：旧条目往前提，锚 19 到了第 9 页（从 0 数的 8）的第一行
    got = read_chictr(anchored(9, 1, 19), records=2)
    assert "resume_anchor_lost" not in got
    assert read_ids(got) == [20]  # 锚的下一条
    assert [u.rsplit("=", 1)[1] for u in chictr["lists"][:3]] == ["10", "11", "9"]  # 退一页：直接取前一页，不是从头翻
    after = json.loads(got["next_continuation"]["cursor"])
    assert after["anchor"] == proj(20) and after["page"] == 8


def test_resume_anchor_lost_reads_from_the_head_of_the_recorded_page_and_says_so(chictr):
    chictr["rows"].remove(19)  # 锚被撤了，别处也没有
    got = read_chictr(anchored(9, 1, 19), records=2)
    assert got["resume_anchor_lost"] is True and read_ids(got) == [chictr["rows"][18]]
    assert got["list_requests"] >= 3  # 记下的页、前一页、再回到记下的页首


def test_resume_cursor_without_an_anchor_is_read_by_row_once_and_gives_an_anchored_one_back(chictr):
    got = read_chictr(cursor(i=19, page=9, row=1), records=2)  # M36 第一次交付写出的位置：有页有行，没有锚
    assert "resume_anchor_lost" not in got and chictr["lists"][0] == f"{CHICTR}?page=10"
    assert read_ids(got) == [19]  # 沿用老行为：从记下的那一页的页首读起
    assert json.loads(got["next_continuation"]["cursor"])["anchor"] == proj(19)


def test_anchor_of_the_last_row_on_a_page_makes_the_next_leg_start_on_the_next_page(chictr):
    first = read_chictr(None, records=4)  # 第 1 页两行都读完，停在页末
    after = json.loads(first["next_continuation"]["cursor"])
    assert (after["page"], after["row"], after["anchor"]) == (0, 2, proj(2))
    chictr["lists"].clear()
    second = read_chictr(FetchContinuation(cursor=first["next_continuation"]["cursor"], read_count=2), records=4)
    assert read_ids(second) == [3, 4] and chictr["lists"][0] == f"{CHICTR}?page=1"  # 在记下的页里找到锚，接着读下一页
    assert json.loads(second["next_continuation"]["cursor"])["page"] == 1


def test_anchor_of_the_last_row_of_the_whole_list_ends_the_read_without_an_error(chictr):
    chictr["rows"] = [1, 2]
    got = read_chictr(anchored(0, 2, 2), records=4)
    assert got["error"] is None and got["upstream_pagination_exhausted"] and got["records"] == []


# ---- 卡住要报错：no_progress ---------------------------------------------------------------------------------


def run_row(cursor_text, max_records=3):
    return {"kind": "fetch", "id": "r", "attempt": 1,
            "request_payload": {"max_records": max_records, "continuation": {"cursor": cursor_text, "read_count": 1}}}


def test_no_progress_is_a_failure_that_names_the_budget_and_what_to_do():
    from store import records

    coverage = {"next_continuation": {"cursor": '{"i": 3}', "read_count": 3}}
    error = records._stuck(run_row('{"i": 3}', 3), coverage, [])
    assert error["code"] == "no_progress" and "条数额度是 3" in error["message"] and "调大" in error["message"]
    assert records._stuck(run_row('{"i": 3}'), coverage, ["new-version"]) is None  # 读到了新版本：不算卡住
    assert records._stuck(run_row('{"i": 2}'), coverage, []) is None  # 位置前进了
    assert records._stuck({"kind": "fetch", "request_payload": {}}, coverage, []) is None  # 第一段没有上一个位置
    assert records._stuck(run_row('{"i": 3}'), {}, []) is None  # 读到底了，没有下一个位置


def test_no_progress_run_is_recorded_as_failed_even_when_it_only_met_versions_it_already_had():
    from unittest.mock import MagicMock

    from store import records

    conn = MagicMock()
    coverage = {"next_continuation": {"cursor": "X", "read_count": 0}}
    records._close_run(conn, run_row("X"), ["old-version"], [], coverage, None, "now")
    params = conn.execute.call_args.args[1]
    assert params["state"] == "failed" and json.loads(params["error"])["code"] == "no_progress"
    assert json.loads(params["coverage"])["same_version_count"] == 1


def leg(next_cursor=None, error=None, **cover):
    return {"state": "failed" if error else "completed", "error": error,
            "coverage": {"requests": 4, "list_requests": 2, "adopted_count": 3,
                         **({"next_continuation": {"cursor": json.dumps(next_cursor), "read_count": 0}} if next_cursor else {}),
                         **cover}}


def test_no_progress_stops_read_leg_at_once_and_the_summary_line_says_so(monkeypatch, capsys):
    answers = iter([leg({"page": 63, "row": 3}), leg({"page": 63, "row": 3}, error={"code": "no_progress", "message": "m"}),
                    leg({"page": 64, "row": 1})])
    monkeypatch.setattr(read_leg, "read_one_leg", lambda request: next(answers))
    monkeypatch.setattr(read_leg, "preflight_bad", lambda source: [])
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://user@host/fabric_check")
    assert read_leg.main(["cde_zdyz", "--page", "64", "--records", "3", "--legs", "4"]) == 1
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last["error"] == "no_progress" and last["legs"] == 2  # 第三段没有读
    assert last["positions"] == [[64, 3], [64, 3]] and last["requests"] == [4, 4] and last["list_requests"] == [2, 2]


def test_no_progress_stops_backfill_source_at_once_with_a_json_line_and_a_nonzero_exit(monkeypatch, capsys):
    from ops import backfill_source

    stuck = SimpleNamespace(state="failed", coverage={}, id="r", error={"code": "no_progress", "message": "把条数额度调大"})
    monkeypatch.setattr(backfill_source, "read_leg", lambda *args: stuck)
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://user@host/fabric_check")
    monkeypatch.setattr(sys, "argv", ["backfill_source.py", "chictr"])
    assert backfill_source.main() == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["error"] == "no_progress"


def test_the_positions_of_the_legs_are_pages_counted_from_one_and_move_strictly_forward():
    assert read_leg.position({"next_continuation": {"cursor": json.dumps({"page": 63, "row": 3})}}) == [64, 3]
    assert read_leg.position({"next_continuation": {"cursor": json.dumps({"page": 63, "row": 10})}}) == [64, 10]  # 页末
    assert read_leg.position({"next_continuation": {"cursor": json.dumps({"page": 64, "row": 1})}}) == [65, 1]  # 下一段
    assert read_leg.position({"next_continuation": {"cursor": json.dumps({"i": 250, "nx": BASE + "?page=3"})}}) == [3, 50]
    assert read_leg.position({}) is None
    legs = [leg({"page": 63, "row": 3}), leg({"page": 63, "row": 10}), leg({"page": 64, "row": 2})]
    positions = read_leg.summary(legs)["positions"]
    assert positions[0] > [64, 0] and positions == sorted(positions) and len(set(map(tuple, positions))) == 3


# ---- --page 和 --at ----------------------------------------------------------------------------------------


def test_read_leg_page_counts_from_one_and_needs_no_page_size():
    assert read_leg.start_continuation("chictr", CHICTR, page=3) == {"i": 0, "a": 0, "p": 0, "page": 2, "row": 0}
    assert read_leg.start_continuation("nmpa", "u", page=15) == {"i": 280, "a": 0, "p": 0, "page": 14, "row": 0}
    assert "skip=200" in read_leg.start_continuation("fda_api_enforcement", "records", page=3)["nx"]
    with pytest.raises(SystemExit):
        read_leg.parse(["nmpa", "--page", "3", "--at", "10"])  # 两个互斥


def test_read_leg_at_is_refused_for_a_source_without_page_size_and_main_says_at_unsupported(monkeypatch, capsys):
    monkeypatch.setattr(read_leg, "preflight_bad", lambda source: [])
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://user@host/fabric_check")
    assert "page_size" not in site_crawler.SITE_PROFILES["fda_drug_safety"]
    assert read_leg.main(["fda_drug_safety", "--at", "10", "--records", "1"]) == 2
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last["error"] == "at_unsupported" and "--page" in last["message"]
    with pytest.raises(read_leg.AtUnsupported):
        read_leg.start_continuation("chictr", CHICTR, at=10)


def test_resume_anchor_in_a_click_list_jumps_to_the_recorded_page_and_reads_from_the_row_after_it(monkeypatch, chictr):
    page = _Browser()
    install_browser(monkeypatch, page)
    anchor = "https://www.cde.org.cn/zdyz/domesticinfopage?zdyzIdCODE=6-0"
    got = read_public(FetchRequest(source_id="cde_zdyz", query=ZDYZ, max_records=2,
                                   continuation=cursor(i=51, page=5, row=1, anchor=anchor)))
    assert [r.source_record_id for r in got["records"] if "#attachment" not in r.source_record_id] == [anchor.replace("6-0", "6-1")]
    assert page.log == ["goto", "jump:6", "next"]  # 一次跳页；读完这一页的最后一条才点“下一页”
    after = json.loads(got["next_continuation"]["cursor"])
    assert (after["page"], after["row"], after["anchor"]) == (5, 2, anchor.replace("6-0", "6-1"))


@pytest.fixture
def openfda_five(monkeypatch):
    """每页 5 条（额度 3 条的段会停在页中间）；地址里的 page=N 是页号，响应头 Link 指向下一页。"""
    asked = []

    def get(url, params=None, **kwargs):
        full = str(httpx.URL(url).copy_merge_params(params)) if params else url
        asked.append(full)
        number = int(full.split("page=")[1].split("&")[0]) if "page=" in full else 1
        headers = {"Link": f'<{BASE}?limit=100&sort=report_date%3Adesc&page={number + 1}>; rel="next"'}
        body = {"meta": {"results": {"total": 9999}}, "results": [record(number * 10 + k) for k in range(5)]}
        return httpx.Response(200, json=body, headers=headers, request=httpx.Request("GET", full))

    monkeypatch.setattr(_openfda_base.transport, "get", get)
    return asked


def test_resume_openfda_small_budget_legs_skip_the_rows_of_the_page_already_read(openfda_five):
    """额度比一页小：续读取记下的那一页，按 row 跳过本页已读完的前几条，从下一条读起；每段位置前进、读到的是不同的行。"""
    request, ids, cursors = None, [], []
    for _ in range(4):
        got = read_fda(request, records=3)
        assert got["error"] is None and len(got["records"]) == 3 and got["list_requests"] <= 2
        ids += [item.source_record_id for item in got["records"]]
        cursors.append(got["next_continuation"]["cursor"])
        request = FetchContinuation(**got["next_continuation"])
    assert len(set(ids)) == 12 and len(set(cursors)) == 4  # 没有重读，位置每段都不同
    assert json.loads(cursors[0])["row"] == 3 and json.loads(cursors[1])["row"] == 1


def test_resume_openfda_row_zero_still_reads_from_the_page_head(openfda):
    got = read_fda(cursor(i=9, nx=f"{BASE}?limit=100&sort=report_date%3Adesc&page=3", row=0))
    assert [item.source_record_id for item in got["records"]] and len(got["records"]) == 3
