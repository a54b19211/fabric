"""M35-R3：版本和回执里记清楚入口——payload.entry、rows_listed、站上总数（cde / cde_zdyz 的“共 N 条”）、http_status。

不连库、不联网：请求、浏览器、页面都换成替身。"""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock

import httpx
import pytest

from fetch import pagination, rate, site_crawler, sources, transport, web_client
from fetch.pagination import JsClickDriver, make_driver
from fetch.projection import project_record
from fetch.sources import read_entry, read_public
from ops import recollect
from store import records
from store.record_models import ArchiveRecord, FetchRequest

URL = "https://synthetic.invalid/x"
START = "https://www.cde.org.cn/main/policy/listpage/9f9c74c73e0f8f56a8bfbc646055026d"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    transport.reset_sent()


def answering(*answers):
    answers = list(answers)

    def respond(request):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.Client(transport=httpx.MockTransport(respond))


# ---- http_status：transport.get ---------------------------------------------------------------------------


def test_get_counts_every_status_and_a_timeout_as_error():
    transport.get(URL, client=answering(httpx.Response(200)))
    transport.get(URL, client=answering(httpx.Response(200)))
    transport.get(URL, client=answering(httpx.Response(404)))
    with pytest.raises(httpx.ConnectTimeout):
        transport.get(URL, client=answering(httpx.ConnectTimeout("t")), tries=1)
    assert transport.SENT["status"] == {"200": 2, "404": 1, "error": 1}


def test_get_counts_each_attempt_of_a_retry_and_a_connection_failure(monkeypatch):
    from settings import APP

    monkeypatch.setattr(APP, "TASK_RETRIES", 2)
    client = answering(httpx.ConnectTimeout("t"), httpx.ConnectTimeout("t"), httpx.Response(200))
    assert transport.get(URL, client=client).status_code == 200
    with pytest.raises(httpx.ConnectError):
        transport.get(URL, client=answering(httpx.ConnectError("refused")))
    assert transport.SENT["status"] == {"error": 3, "200": 1}
    assert transport.SENT["requests"] == 4  # 每个请求恰好记一个状态（或一个 error）


def test_get_counts_the_status_of_a_response_that_is_too_large():
    with pytest.raises(ValueError, match="response_too_large"):
        transport.get(URL, client=answering(httpx.Response(200, content=b"a" * 50)), cap=10)
    assert transport.SENT["status"] == {"200": 1}


def test_the_counts_start_from_zero_for_every_read(monkeypatch):
    transport.get(URL, client=answering(httpx.Response(200)))
    first = dict(transport.SENT["status"])
    monkeypatch.setattr(sources, "_read_public_api", lambda request: {"records": []})
    got = read_public(FetchRequest(source_id="clinicaltrials", query="*"))
    assert first == {"200": 1} and got["http_status"] == {} and got["requests"] == 0
    transport.note_status(412)
    assert transport.SENT["status"] == {"412": 1}
    assert read_public(FetchRequest(source_id="clinicaltrials", query="*"))["http_status"] == {}


# ---- http_status：浏览器和 scrapling -----------------------------------------------------------------------


class _Page:
    def __init__(self, status):
        self.status = status


def _browser(monkeypatch, answer):
    def get(url, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return _Page(answer)

    monkeypatch.setattr(web_client, "StealthyFetcher", type("S", (), {"fetch": staticmethod(get)}))
    monkeypatch.setattr(web_client, "Fetcher", type("F", (), {"get": staticmethod(get)}))


def test_a_browser_page_counts_the_final_response_status_even_when_it_is_refused(monkeypatch):
    _browser(monkeypatch, 200)
    web_client.fetch_page(URL)
    web_client.fetch_page(URL, use_simple_fetch=True)
    _browser(monkeypatch, 412)
    with pytest.raises(RuntimeError, match="HTTP 412"):
        web_client.fetch_page(URL)
    assert transport.SENT["status"] == {"200": 2, "412": 1} and transport.SENT["requests"] == 3


def test_a_browser_page_that_cannot_be_opened_counts_an_error(monkeypatch):
    monkeypatch.setattr(transport, "OPEN_RETRY_SECONDS", 0)
    _browser(monkeypatch, TimeoutError("30000ms"))
    with pytest.raises(TimeoutError):
        web_client.fetch_page(URL)
    assert transport.SENT["status"] == {"error": 2}  # 打开超时再试一次（M39-R13），两次都超时：两个 error


def test_note_page_ignores_a_page_without_a_status():
    transport.note_page(object())
    transport.note_page(None)
    assert transport.SENT["status"] == {}


def test_opening_a_list_page_in_the_browser_counts_its_status_or_an_error(monkeypatch):
    monkeypatch.setattr(transport, "OPEN_RETRY_SECONDS", 0)
    class Pw:
        def __init__(self, answer):
            self.answer = answer

        def goto(self, url, **kwargs):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    pagination.open_list_page(Pw(_Page(200)), URL)
    pagination.open_list_page(Pw(None), URL)  # 没有发生导航：不记
    with pytest.raises(TimeoutError):
        pagination.open_list_page(Pw(TimeoutError("t")), URL)
    assert transport.SENT["status"] == {"200": 1, "error": 2}  # 超时的那个打开页面再试了一次（M39-R13）


# ---- cde / cde_zdyz：分页控件上的“共 N 条” ----------------------------------------------------------------


class _El:
    def __init__(self, text, visible=True):
        self.text, self.visible = text, visible

    def inner_text(self):
        return self.text

    def is_visible(self):
        return self.visible


class _Pw:
    """列表页：分页控件的元素（每个页签一个，隐藏的不算）。"""

    def __init__(self, *elements, ready=True):
        self.elements, self.ready = elements, ready

    def wait_for_selector(self, selector, **kwargs):
        if not self.ready:
            raise TimeoutError("no pager")

    def query_selector_all(self, selector):
        return list(self.elements)


@pytest.mark.parametrize("site", ["cde", "cde_zdyz"])
def test_the_two_cde_sites_read_the_total_off_the_pager(site):
    profile = site_crawler.SITE_PROFILES[site]
    driver = make_driver(site, profile, profile["start_urls"][0])
    assert isinstance(driver, JsClickDriver) and driver.total is None
    assert driver._read_total(_Pw(_El("共 117 条"))) == 117
    assert driver._read_total(_Pw(_El("共 99 条", visible=False), _El("1 2 共 508 条 到第 页"))) == 508  # 隐藏的页签不算
    assert driver._read_total(_Pw(_El("共 99 条", visible=False))) is None
    assert driver._read_total(_Pw(_El("1 2 3"))) is None
    assert driver._read_total(_Pw(ready=False)) is None


def test_a_site_without_total_selector_reports_no_total():
    profile = site_crawler.SITE_PROFILES["nmpa"]
    driver = make_driver("nmpa", profile, profile["start_urls"][0])
    assert "total_selector" not in profile and driver.total is None


# ---- rows_listed 和 source_total：列表网页站点 -------------------------------------------------------------


@pytest.fixture
def fake_web(monkeypatch, tmp_path):
    def fetch_page(url, **kwargs):
        transport.wait(url)
        transport.note_status(200)
        return {"page": _Page(200), "url": url, "uuid": "u", "timestamp": "t", "cookies": []}

    def route_webpage(page_data, site_key=None):
        return {"uuid": "u", "title": "标题", "publish_date": "2026-11-01", "markdown": "# 标题\n\n正文。",
                "parse_method": "css_extract", "attachment_links": [{"url": URL + "/a.doc", "name": "附件"}],
                "extra": {}, "source_url": page_data["url"], "source_site": site_key}

    def download(pdf_url, parent_uuid="", source_site="", cookies=None, store_as="", proxy=None):
        transport.wait(pdf_url)
        transport.note_status(200)
        path = tmp_path / "att.doc"
        path.write_bytes(b"\xd0\xcf\x11\xe0 synthetic")
        return {"uuid": "f", "local_path": str(path), "source_url": pdf_url, "file_ext": ".doc", "skipped": False,
                "file_name": ""}

    monkeypatch.setattr(site_crawler, "fetch_page", fetch_page)
    monkeypatch.setattr(site_crawler, "route_webpage", route_webpage)
    monkeypatch.setattr(site_crawler, "download_pdf", download)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")


def _driver(monkeypatch, urls, total=None):
    class Driver:
        def iter_detail_urls(self):
            yield from urls

    Driver.total = total
    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())


def test_rows_listed_counts_every_row_on_the_list_including_the_skipped_ones(fake_web, monkeypatch):
    drug = "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/ypqtggtg/20261111164740198.html"
    urls = [drug, "https://www.nmpa.gov.cn/xxgk/ggtg/ylqxggtg/20261111164740111.html",
            "https://www.cde.org.cn/main/news/viewInfoCommon/abc",
            "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/x/20261111164740198.html"]
    _driver(monkeypatch, urls)
    got = read_public(FetchRequest(source_id="nmpa", query="https://www.nmpa.gov.cn/yaopin/ypggtg/index.html",
                                   max_records=100))
    assert len(got["skipped_items"]) == 3 and got["rows_listed"] == 4
    assert got["http_status"] == {"200": 2}  # 一个详情页、一个附件
    assert got["entry"] == "https://www.nmpa.gov.cn/yaopin/ypggtg/index.html"


def test_rows_listed_of_the_segments_add_up_to_the_list_when_a_read_resumes(fake_web, monkeypatch):
    """第二页的附件读到一半预算用完：这一行归到下一段（下一段从它接着读），各段之和就是列表的行数，不重复。"""
    urls = [f"https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/{i:04d}.html" for i in range(5)]
    _driver(monkeypatch, urls)
    start = site_crawler.SITE_PROFILES["nmpa"]["start_urls"][0]
    first = read_public(FetchRequest(source_id="nmpa", query=start, max_records=3))
    cont = first["next_continuation"]
    second = read_public(FetchRequest(source_id="nmpa", query=start, max_records=100, continuation=cont))
    assert first["stop_reason"] == "record_budget" and second["upstream_pagination_exhausted"]
    assert first["rows_listed"] + second["rows_listed"] == 5


def test_rows_listed_counts_the_row_that_ended_an_incremental_read(fake_web, monkeypatch):
    urls = [f"https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/{i:04d}.html" for i in range(8)]
    known = set(urls[2:])
    monkeypatch.setattr(records, "stored_unchanged", lambda source, item: item.source_record_id in known)
    _driver(monkeypatch, urls)
    start = site_crawler.SITE_PROFILES["nmpa"]["start_urls"][0]
    got = read_public(FetchRequest(source_id="nmpa", query=start, max_records=100, known_stop=3))
    assert got["stop_reason"] == transport.KNOWN and got["rows_listed"] == 5  # 2 条新的 + 3 条已存的


def test_a_list_site_reports_the_site_total_its_driver_found_and_other_reads_have_no_rows_listed(fake_web, monkeypatch):
    _driver(monkeypatch, ["https://www.cde.org.cn/main/policy/view/1"], total=117)
    got = read_public(FetchRequest(source_id="cde", query=START, max_records=100))
    assert got["source_total"] == 117 and got["rows_listed"] == 1
    by_url = read_public(FetchRequest(source_id="nmpa", query="by_url",
                                      source_record_ids=["https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/0001.html"]))
    assert by_url["rows_listed"] is None and by_url["entry"] is None


# ---- payload.entry -----------------------------------------------------------------------------------------


def test_the_entry_of_a_read_is_its_query_except_for_reads_that_do_not_start_from_an_entry():
    assert read_entry(FetchRequest(source_id="cde", query=START)) == START
    assert read_entry(FetchRequest(source_id="clinicaltrials", query="AREA[Phase]PHASE3")) == "AREA[Phase]PHASE3"
    assert read_entry(FetchRequest(source_id="nmpa", query="by_url", source_record_ids=["https://x"])) is None
    assert read_entry(FetchRequest(source_id="nmpa", query="stored_attachments", source_record_ids=["https://x"])) is None
    assert read_entry(FetchRequest(source_id="clinicaltrials", query="*", source_record_ids=["NCT01234567"])) is None


def test_a_table_site_record_has_its_entry_as_source_url():
    profile = site_crawler.SITE_PROFILES["cde_xxgk"]
    start = profile["start_urls"][0]
    driver = make_driver("cde_xxgk", profile, start)
    row = driver._table_rows("受理品种", [["序号", "受理号", "药品名称"], ["1", "CXHL2600001", "某药"]])[0]
    assert row["source_url"] == start == read_entry(FetchRequest(source_id="cde_xxgk", query=start))


def test_every_new_version_carries_the_entry_in_its_payload():
    raw = json.dumps({"schema_version": site_crawler.RECORD_SCHEMA, "role": "site_record", "site": "cde_xxgk",
                      "url": START, "record_id": "r1", "parsed": {"title": "t", "markdown": "# t"}, "raw": None,
                      "attachments": []}, ensure_ascii=False)
    item = ArchiveRecord(source_record_id="r1", record_kind="document", raw_content=raw)
    projected = project_record("cde_xxgk", item)
    now = datetime(2026, 11, 26, tzinfo=timezone.utc)
    for entry in (START, None):
        conn = MagicMock()
        records._insert_version(conn, {"source_id": "cde_xxgk", "is_demo": False}, item, projected, "v" * 64, "f" * 64,
                                1, now, None, entry=entry)
        payload = json.loads(conn.execute.call_args_list[0].args[1]["payload"])
        assert payload["entry"] == entry and payload["source_url"] == START


def test_finish_fetch_hands_the_entry_and_the_receipt_counts_on(monkeypatch):
    seen = {}

    @contextmanager
    def begin():
        yield MagicMock()

    monkeypatch.setattr(records, "fabric_engine", lambda: MagicMock(begin=begin))
    monkeypatch.setattr(records, "_run", lambda conn, run_id, lock=False: {"attempt": 1, "state": "running", "source_id": "cde"})
    monkeypatch.setattr(records, "_now", lambda conn: "now")
    monkeypatch.setattr(records, "_view", lambda row: row)

    def publish(conn, run, prepared, now, coverage, **kwargs):
        seen.update(coverage=coverage, **kwargs)

    monkeypatch.setattr(records, "_publish", publish)
    batch = {"records": [], "stop_reason": "upstream_exhausted", "rows_listed": 0, "http_status": {"200": 3, "error": 1},
             "entry": START, "source_total": 117}
    records.finish_fetch("run", 1, batch)
    assert seen["entry"] == START
    assert seen["coverage"]["rows_listed"] == 0 and seen["coverage"]["http_status"] == {"200": 3, "error": 1}
    assert seen["coverage"]["source_total"] == 117
    seen.clear()
    records.finish_fetch("run", 1, {"records": [], "stop_reason": "x"})  # 没有这几项的读取：回执里也没有
    assert "rows_listed" not in seen["coverage"] and "http_status" not in seen["coverage"] and seen["entry"] is None


# ---- ops/recollect.py 打印的合计 ---------------------------------------------------------------------------


def test_recollect_adds_up_the_status_counts_of_every_segment(monkeypatch):
    assert recollect.add_status([{"200": 31, "404": 1}, {"200": 30, "error": 2}, {"error": 1}, {}]) == {
        "200": 61, "404": 1, "error": 3}
    assert recollect.add_status([]) == {}
    conn = MagicMock()
    conn.execute.return_value.all.return_value = [({"200": 2},), ({"200": 1, "412": 1},)]

    @contextmanager
    def begin():
        yield conn

    monkeypatch.setattr(records, "fabric_engine", lambda: MagicMock(begin=begin))
    assert recollect.http_status_total("cde", "2026-11-26") == {"200": 3, "412": 1}
    sql = str(conn.execute.call_args.args[0])
    assert "fabric_runs" in sql and "source_id" in sql and "created_at >= :t" in sql
