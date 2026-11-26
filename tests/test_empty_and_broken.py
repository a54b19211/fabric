"""M37：空和坏分开，一次失败不废整段——空页签（empty_tab）、openFDA 的 5xx 重发（retry_5xx）和每天请求数封顶（daily_quota）、
完整回应函的老信函（crl）、失败原因写具体（error_detail）、有条目读不到也认读到底（bottom_with_unread）、按网址规律翻页的列表记 rows_listed。

不连库、不出网：浏览器、页面、接口响应都换成替身；限速不真等，重发前的睡眠记下秒数不真睡。"""

import json
import sys
import types
from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from fetch import catalog, pagination, plates, rate, reconcile, site_crawler, source_refresh, sources, transport
from fetch.extractors.fda import _openfda_base
from fetch.source_refresh import SourceWatch, _failed, _segment_done, _step
from fetch.sources import read_public
from fetch.windows import cycle_request
from store.record_models import ArchiveRecord, FabricError, FetchContinuation, FetchRequest

REAL_CLIENT = httpx.Client
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
PRIORITY_NI = "https://www.cde.org.cn/main/xxgk/listpage/2f78f372d351c6851af7431c7710a731#拟公示"
CHICTR = "https://www.chictr.org.cn/searchproj.html"
NMPA_LAW = "https://www.nmpa.gov.cn/yaopin/ypfgwj/index.html"
BASE = "https://api.fda.gov/drug/enforcement.json"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """限速不真等；重发前的睡眠记下秒数、不真睡（返回的列表就是各次睡了几秒）。"""
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    pauses = []
    monkeypatch.setattr(transport, "pause", pauses.append)
    monkeypatch.delenv(rate.OPENFDA_KEY, raising=False)
    transport.reset_sent()
    return pauses


def watch_of(watch_id):
    return next(SourceWatch.model_validate(w) for w in catalog.WATCHES if w["id"] == watch_id)


# ---- 空页签：站上报 0 行是读到底，不是失败 -----------------------------------------------------------------------


def fake_playwright(monkeypatch, bodies):
    """JsonListDriver 用的浏览器替身：页面每做一次动作（打开栏目页、点页签），按顺序回 bodies 里的一份列表数据。"""
    queue = list(bodies)

    class Response:
        def __init__(self, data):
            self.data, self.status, self.url = data, 200, "https://www.cde.org.cn/api/getPriorityApprovalList"

        def json(self):
            return {"code": 200, "data": self.data}

    class Expect:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.value = Response(queue.pop(0))
            return False

    class Clickable:
        first = SimpleNamespace(click=lambda: None)

    class Page:
        url = "https://www.cde.org.cn/main/xxgk/listpage/2f78f372d351c6851af7431c7710a731"

        def goto(self, *args, **kwargs):
            return SimpleNamespace(status=200)

        def expect_response(self, predicate, timeout=None):
            return Expect()

        def locator(self, *args, **kwargs):
            return Clickable()

    browser = SimpleNamespace(new_context=lambda **kw: SimpleNamespace(new_page=Page), close=lambda: None)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: browser))

    @contextmanager
    def sync_playwright():
        yield playwright

    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)


def read_tab(monkeypatch, tab_data):
    """读 cde-gs-yx-ni（拟优先审评页签）：栏目页先回一份（默认页签），点页签回 tab_data。"""
    fake_playwright(monkeypatch, [{"total": 3, "records": [{}]}, tab_data])
    return read_public(FetchRequest(source_id="cde_gs", query=PRIORITY_NI, max_records=30))


def test_empty_tab_the_site_reports_zero_rows_is_read_to_the_bottom_and_the_watch_goes_idle(monkeypatch):
    got = read_tab(monkeypatch, {"total": 0, "pages": 0, "current": 1, "records": []})
    assert got["error"] is None and got["records"] == [] and got["stop_reason"] == "upstream_exhausted"
    assert got["upstream_pagination_exhausted"] is True and got["source_total"] == 0
    state = {"request": {"known_stop": 0}}
    _segment_done(watch_of("cde-gs-yx-ni"), state, got, NOW)
    assert state["state"] == "idle" and state["error"] is None
    assert state["source_total"] == 0 and state["bottom_reached_at"] == NOW.isoformat()


def test_empty_tab_without_a_zero_total_and_without_rows_is_still_a_list_empty_failure(monkeypatch):
    for data in ({"records": []}, {"total": None, "records": []}, {}):
        got = read_tab(monkeypatch, data)
        assert got["error"]["code"] == "list_empty" and got["stop_reason"] == "source_failed"
        assert got["upstream_pagination_exhausted"] is False and got["source_total"] is None


# ---- openFDA：接口 5xx 或超时，同一个请求最多再发 2 次（5 秒、15 秒） ---------------------------------------------


def crl(name, **fields):
    return {"file_name": name, "letter_date": "01/01/2020", "letter_type": "COMPLETE RESPONSE",
            "application_number": ["NDA 001"], "text": "x", **fields}


def serve(monkeypatch, answers):
    """依次回 answers 里的 (状态码, JSON[, 响应头]) 或抛一个异常；返回每个请求的查询参数（多要一个是测试错误）。"""
    queue, seen = list(answers), []

    def handler(request):
        seen.append(dict(request.url.params))
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body, *headers = answer
        return httpx.Response(status, json=body, headers=(headers or [{}])[0], request=request)

    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "Client", lambda **kw: REAL_CLIENT(transport=mock, **kw))
    return seen


def crl_page(*names, total=99):
    return 200, {"meta": {"results": {"total": total}}, "results": [crl(name) for name in names]}


def read_crl(**kwargs):
    return sources._read_public_api(FetchRequest(
        **{"source_id": "fda_crl", "query": "*", "max_records": 100, "max_pages": 10, **kwargs}))


def test_openfda_retry_5xx_500_500_200_sends_three_requests_and_waits_5_then_15(monkeypatch, _quiet):
    seen = serve(monkeypatch, [(500, {}), (500, {}), crl_page("a.pdf", total=1)])
    got = read_crl()
    assert len(seen) == 3 and _quiet == [5, 15]
    assert got["error"] is None and got["upstream_pagination_exhausted"] and len(got["records"]) == 1
    assert transport.SENT["requests"] == 3 and transport.SENT["status"] == {"500": 2, "200": 1}


def test_openfda_retry_5xx_three_500s_fail_the_segment_and_say_why(monkeypatch, _quiet):
    seen = serve(monkeypatch, [(500, {}), (502, {}), (503, {})])
    got = read_crl()
    assert len(seen) == 3 and _quiet == [5, 15]  # 第 3 次也不行就不再发
    assert got["stop_reason"] == "source_failed" and got["error"]["code"] == "source_read_failed"
    assert "HTTP 503" in got["error"]["message"]


def test_openfda_retry_5xx_a_timeout_is_resent_the_same_way(monkeypatch, _quiet):
    seen = serve(monkeypatch, [httpx.ReadTimeout("t"), httpx.ConnectTimeout("t"), crl_page("a.pdf", total=1)])
    got = read_crl()
    assert len(seen) == 3 and _quiet == [5, 15] and got["error"] is None
    assert transport.SENT["status"] == {"error": 2, "200": 1}


def test_openfda_retry_5xx_does_not_resend_a_404_a_429_waits_as_before_and_other_hosts_keep_their_rules(monkeypatch, _quiet):
    seen = serve(monkeypatch, [(404, {"error": {"code": "OTHER", "message": "x"}})])
    assert read_crl()["error"]["code"] == "source_read_failed" and len(seen) == 1 and _quiet == []
    seen = serve(monkeypatch, [(429, {}), crl_page("a.pdf", total=1)])
    got = read_crl()  # 429 沿用 transport.get 的老规则（等 TASK_RETRY_DELAY 秒再发），不走 5、15 秒的表
    assert got["error"] is None and len(seen) == 2 and _quiet and _quiet[0] not in (5, 15)
    _quiet.clear()
    seen = serve(monkeypatch, [(500, {})])  # 别的主机的 5xx 不重发（默认规则）
    assert transport.get("https://clinicaltrials.gov/api/v2/studies").status_code == 500
    assert len(seen) == 1 and _quiet == []


def record(number):
    return {"recall_number": f"D-{number:04d}-2026", "product_description": f"药 {number}", "report_date": "20260101",
            "reason_for_recall": "r", "classification": "Class II", "recalling_firm": "firm", "status": "Ongoing",
            "recall_initiation_date": "20251201", "openfda": {}}


def enforcement_page(number, key=None):
    link = f"{BASE}?limit=100&sort=report_date%3Adesc&page={number + 1}" + (f"&api_key={key}" if key else "")
    return (200, {"meta": {"results": {"total": 9999}}, "results": [record(number * 10 + k) for k in range(3)]},
            {"Link": f'<{link}>; rel="next"'})


def test_openfda_retry_5xx_an_enforcement_page_is_resent_too(monkeypatch, _quiet):
    seen = serve(monkeypatch, [(503, {}), enforcement_page(1)])
    got = read_public(FetchRequest(source_id="fda_api_enforcement", query="records", max_records=3))
    assert len(seen) == 2 and _quiet == [5] and len(got["records"]) == 3 and got["error"] is None


# ---- openFDA：每天的请求数封顶（没有密钥 900、有密钥 100,000），到了停在 daily_quota ------------------------------


def counted():
    """今天已发的 openFDA 请求数（计数文件里的第二项）。"""
    return int((rate._gate_dir() / "api.fda.gov.daily").read_text().split()[1])


def test_daily_quota_stops_at_the_limit_and_gives_the_place_to_go_on_from(monkeypatch):
    assert rate.OPENFDA_DAILY == 900 and rate.daily_limit(BASE) == 900 and rate.daily_limit("https://x.invalid/") is None
    monkeypatch.setattr(rate, "OPENFDA_DAILY", 2)
    seen = serve(monkeypatch, [crl_page("a.pdf", "b.pdf"), crl_page("c.pdf", "d.pdf")])
    got = read_crl()
    assert len(seen) == 2 and counted() == 2
    assert got["stop_reason"] == "daily_quota" and got["error"] is None and got["upstream_pagination_exhausted"] is False
    assert len(got["records"]) == 4 and got["next_continuation"] == {"cursor": "skip:4", "read_count": 4}


def test_daily_quota_a_new_day_counts_again_and_the_read_goes_on_from_where_it_stopped(monkeypatch):
    monkeypatch.setattr(rate, "OPENFDA_DAILY", 1)
    monkeypatch.setattr(rate, "_today", lambda: date(2026, 11, 27))
    seen = serve(monkeypatch, [crl_page("a.pdf"), crl_page("b.pdf", total=2)])
    first = read_crl()
    assert first["stop_reason"] == "daily_quota" and first["next_continuation"]["read_count"] == 1
    stuck = read_crl(continuation=FetchContinuation(**first["next_continuation"]))  # 同一天再读：一个请求也发不出去
    assert len(seen) == 1 and stuck["stop_reason"] == "daily_quota" and stuck["records"] == []
    monkeypatch.setattr(rate, "_today", lambda: date(2026, 11, 28))
    second = read_crl(continuation=FetchContinuation(**first["next_continuation"]))
    assert len(seen) == 2 and seen[1]["skip"] == "1" and counted() == 1  # 第二天从记下的位置接着读，重新数
    assert second["upstream_pagination_exhausted"] and [r.source_record_id.split("#")[0] for r in second["records"]] == ["b.pdf"]


def test_daily_quota_counts_every_request_that_goes_out_including_the_resends(monkeypatch):
    serve(monkeypatch, [(500, {}), (500, {}), crl_page("a.pdf", total=1)])
    read_crl()
    assert counted() == 3
    monkeypatch.setattr(rate, "OPENFDA_DAILY", 4)
    serve(monkeypatch, [(500, {}), (500, {})])  # 第 4 个号用完：第 3 次重发发不出去
    got = read_crl()
    assert counted() == 4 and got["stop_reason"] == "daily_quota" and got["error"] is None
    serve(monkeypatch, [(200, {})])
    assert transport.get("https://clinicaltrials.gov/x").status_code == 200 and counted() == 4  # 别的主机不取号


def test_daily_quota_with_the_openfda_key_the_limit_is_100000_and_the_key_is_sent_but_never_kept(monkeypatch):
    monkeypatch.setenv(rate.OPENFDA_KEY, "SECRET-KEY-123")
    assert rate.daily_limit(BASE) == 100_000
    monkeypatch.setattr(rate, "OPENFDA_DAILY", 1)  # 没有密钥时的上限，有密钥不受它管
    seen = serve(monkeypatch, [crl_page("a.pdf"), crl_page("b.pdf", total=1)])
    got = read_crl(max_pages=1)
    assert [call["api_key"] for call in seen] == ["SECRET-KEY-123"] and got["stop_reason"] == "page_budget"
    assert "SECRET-KEY-123" not in json.dumps(got["next_continuation"]) and got["error"] is None
    read_crl()  # 一个 IP 一天 1 次的老上限对有密钥的读取不再管用
    assert len(seen) == 2 and all(call["api_key"] == "SECRET-KEY-123" for call in seen)


def test_daily_quota_openfda_site_stops_with_the_next_page_as_the_place_and_no_key_in_it(monkeypatch):
    monkeypatch.setenv(rate.OPENFDA_KEY, "SECRET-KEY-123")
    monkeypatch.setattr(rate, "OPENFDA_DAILY_KEYED", 1)
    seen = serve(monkeypatch, [enforcement_page(1, key="SECRET-KEY-123"), enforcement_page(2)])
    got = read_public(FetchRequest(source_id="fda_api_enforcement", query="records", max_records=100))
    assert len(seen) == 1 and seen[0]["api_key"] == "SECRET-KEY-123" and len(got["records"]) == 3
    assert got["stop_reason"] == "daily_quota" and got["error"] is None
    after = json.loads(got["next_continuation"]["cursor"])
    assert after["nx"].endswith("page=2") and after["row"] == 0 and "SECRET" not in json.dumps(got["next_continuation"])
    assert _openfda_base.strip_api_key(f"{BASE}?api_key=k&page=2") == f"{BASE}?page=2"


def test_daily_quota_a_watch_waits_for_the_next_day_and_keeps_its_place(monkeypatch):
    monkeypatch.setattr(rate, "_today", lambda: date(2026, 11, 27))
    watch = watch_of("fda-enforcement")
    place = {"cursor": '{"i": 300, "a": 0, "p": 0, "nx": "https://api.fda.gov/x?page=4", "row": 0}', "read_count": 300}
    state = {"request": {"known_stop": 0}, "segments": 2, "fail_streak": 1, "error": {"code": "x"}}
    _segment_done(watch, state, {"stop_reason": "daily_quota", "next_continuation": place}, NOW)
    assert state["request"]["continuation"] == place and state["state"] == "idle" and state["error"] is None
    assert state["next_check_at"] == "2026-11-28T00:00:00+00:00" and "bottom_reached_at" not in state
    same = {"request": {"known_stop": 0, "continuation": place}}  # 一个请求也没发出去：位置没变，也不算卡住
    _segment_done(watch, same, {"stop_reason": "daily_quota", "next_continuation": place}, NOW)
    assert same["state"] == "idle" and same["request"]["continuation"] == place


# ---- 完整回应函：缺类型或申请号的老信函用文件名做身份 ---------------------------------------------------------------


def test_crl_old_letters_without_a_type_or_an_application_are_stored_with_the_file_name_as_identity(monkeypatch):
    serve(monkeypatch, [(200, {"meta": {"results": {"total": 3}}, "results": [
        crl("021164Orig1s000OtherActionLtrs.pdf", letter_type=None),
        crl("019999Orig1s000OtherActionLtrs.pdf", application_number=None, company_name="Old Co"), crl("b.pdf")]})])
    got = read_crl()
    ids = [r.source_record_id for r in got["records"]]
    assert [i.split("#")[0] for i in ids[:2]] == ["021164Orig1s000OtherActionLtrs.pdf", "019999Orig1s000OtherActionLtrs.pdf"]
    assert all("#" in i for i in ids[:2]) and ids[2].startswith("b.pdf#") and got["unread_items"] == [] and got["error"] is None
    old = sources.project_record("fda_crl", got["records"][1])
    assert old["facts"]["identity"] == "file_name" and old["title"] == "Old Co - COMPLETE RESPONSE (01/01/2020)"
    assert "identity" not in sources.project_record("fda_crl", got["records"][2])["facts"]


def test_crl_the_same_file_name_listed_twice_with_the_same_content_is_one_record(monkeypatch):
    old = crl("021164Orig1s000OtherActionLtrs.pdf", letter_type=None)
    serve(monkeypatch, [(200, {"meta": {"results": {"total": 3}}, "results": [old, dict(old), crl("b.pdf")]})])
    got = read_crl()
    assert [r.source_record_id.split("#")[0] for r in got["records"]] == ["021164Orig1s000OtherActionLtrs.pdf", "b.pdf"]
    assert got["unread_items"] == [] and got["error"] is None


def test_crl_the_same_file_name_with_three_different_contents_is_three_records(monkeypatch):
    name = "021164Orig1s000OtherActionLtrs.pdf"
    rows = [crl(name, letter_type=None, letter_date=day, text="t" + day) for day in ("03/15/2002", "11/02/2007", "06/23/2004")]
    serve(monkeypatch, [(200, {"meta": {"results": {"total": 3}}, "results": rows})])
    got = read_crl()
    ids = [r.source_record_id for r in got["records"]]
    assert len(set(ids)) == 3 and all(i.startswith(name + "#") for i in ids)
    assert got["error"] is None and got["unread_items"] == []
    assert all(sources.project_record("fda_crl", r)["facts"]["identity"] == "file_name" for r in got["records"])


def test_crl_a_placeholder_row_is_still_skipped_and_a_letter_with_a_text_but_no_file_name_is_unread(monkeypatch):
    placeholder = {"file_name": "Under Review for Release", "letter_date": "02/27/2026", "letter_type": None,
                   "application_number": None, "company_name": "Chiesi", "text": ""}
    nameless = {**crl("x"), "file_name": None, "letter_type": None}
    serve(monkeypatch, [(200, {"meta": {"results": {"total": 3}}, "results": [placeholder, nameless, crl("a.pdf")]})])
    got = read_crl()
    assert [r.source_record_id.split("#")[0] for r in got["records"]] == ["a.pdf"]
    assert got["skipped_items"] == [{"id": "Under Review for Release", "reason": "信函待发布：没有类型、申请号和正文"}]
    assert len(got["unread_items"]) == 1 and got["error"]["code"] == "items_unread"
    with pytest.raises(FabricError):
        sources.crl_id(placeholder)


# ---- 失败原因写具体：计划状态的 error.detail ----------------------------------------------------------------------


def stub_runs(monkeypatch, runs):
    calls = {"created": []}

    def create_fetch(request):
        calls["created"].append(request)
        return runs[len(calls["created"]) - 1], True

    monkeypatch.setattr(source_refresh.records, "create_fetch", create_fetch)
    monkeypatch.setattr(source_refresh.records, "read_run", lambda run_id: runs[len(calls["created"]) - 1])
    monkeypatch.setattr(source_refresh.records, "disk_status", lambda: {"low": False})
    return calls


def a_run(state, error=None):
    return SimpleNamespace(id="r-" + state, attempt=1, state=state, created_at=NOW, error=error, coverage={})


def test_error_detail_a_failed_segment_gives_the_runs_error_code_and_message(monkeypatch):
    error = {"code": "source_read_failed", "message": "公开来源读取或格式校验失败（HTTP 500）；已读原件单独保留"}
    stub_runs(monkeypatch, [a_run("failed", error)])
    state = {}
    _step(watch_of("fda-crl"), state, NOW)
    assert state["state"] == "failed" and state["error"]["code"] == "source_watch_failed"
    assert state["error"]["message"] == "这一段读取失败"
    assert "source_read_failed" in state["error"]["detail"] and "HTTP 500" in state["error"]["detail"]


def test_error_detail_a_failed_run_without_an_error_says_its_state_and_a_failure_with_no_run_has_none(monkeypatch):
    stub_runs(monkeypatch, [a_run("failed")])
    state = {}
    _step(watch_of("fda-crl"), state, NOW)
    assert "failed" in state["error"]["detail"]
    other = {}
    _failed(watch_of("fda-crl"), other, FabricError("source_watch_disk_low", "磁盘低水位", 503), NOW)
    assert other["error"] == {"code": "source_watch_disk_low", "message": "磁盘低水位", "detail": None}


def test_error_detail_is_cleared_when_the_next_segment_succeeds():
    state = {"request": {"known_stop": 0}, "error": {"code": "source_watch_failed", "message": "m", "detail": "d"}}
    _segment_done(watch_of("fda-crl"), state, {"upstream_pagination_exhausted": True}, NOW)
    assert state["error"] is None


# ---- 有条目读不到，也认“读到底” ------------------------------------------------------------------------------------


@pytest.fixture
def cycle_db(monkeypatch):
    @contextmanager
    def begin():
        yield None

    monkeypatch.setattr(source_refresh.records, "fabric_engine", lambda: SimpleNamespace(begin=begin))
    monkeypatch.setattr(reconcile, "cycle_tally", lambda conn, source, query, until: {
        "segments": 2, "rows_listed": 10, "skipped": 0, "unread": 1, "dup_rows": 0})
    monkeypatch.setattr(reconcile, "stored_counts", lambda conn, watches: {watches[0][0]: 9})


UNREAD = [{"url": "https://x.invalid/9", "reason": "HTTP 403"}]
WENT_THROUGH = {"stop_reason": "items_unread", "upstream_pagination_exhausted": False, "bottom_reached": True,
                "unread_items": UNREAD, "error": {"code": "items_unread", "message": "有 1 条读不到"}}


def test_bottom_with_unread_the_watch_records_the_bottom_keeps_the_unread_and_reads_in_full_next(cycle_db):
    watch = watch_of("nmpa-ggtg")
    state = {"request": {"known_stop": 0}}  # 从没读到过底的入口，这一周期读到底了、有一条读不到
    _segment_done(watch, state, WENT_THROUGH, NOW)
    assert state["bottom_reached_at"] == NOW.isoformat() and state["state"] == "idle" and state["last_success_at"]
    assert state["read_all"] is True  # 下一周期不在已存的上停，整份重读，读不到的那条才会再碰到
    assert cycle_request(watch, state, NOW)[0]["known_stop"] == 0
    assert state["reconciled"]["unread"] == 1 and state["reconciled"]["at"] == NOW.isoformat()  # 对账也写了
    again = {"request": {"known_stop": 0}, "bottom_reached_at": "2026-11-20T00:00:00+00:00", "read_all": True}
    _segment_done(watch, again, WENT_THROUGH, NOW)  # 这一周期是那次整份重读，仍有读不到的（死链）：不再来第二次
    assert again["read_all"] is False and again["bottom_reached_at"] == NOW.isoformat()
    assert cycle_request(watch, again, NOW)[0]["known_stop"] > 0


def test_bottom_with_unread_not_reaching_the_bottom_records_nothing(cycle_db):
    watch = watch_of("nmpa-ggtg")
    cut = {"request": {"known_stop": 0}}  # 额度用完、没翻到底，已读的里有读不到的
    _segment_done(watch, cut, {"stop_reason": "record_budget", "unread_items": UNREAD,
                               "next_continuation": {"cursor": "c", "read_count": 3}}, NOW)
    assert "bottom_reached_at" not in cut and cut["state"] == "running" and "reconciled" not in cut
    known = {"request": {"known_stop": 3}}  # 增量读取读到已存的就停：也没翻到底
    _segment_done(watch, known, {**WENT_THROUGH, "bottom_reached": False}, NOW)
    assert "bottom_reached_at" not in known and "reconciled" not in known and known["read_all"] is True


def list_site(monkeypatch, tmp_path, rows, broken=()):
    """chictr：一页两个详情页，rows 是站上的文章编号；broken 里的编号详情页读不出来。每篇文章一个附件以外什么都没有。"""
    def list_page(url, **kwargs):
        number = int(url.rsplit("=", 1)[1])
        links = [SimpleNamespace(attrib={"href": f"/showproj.html?proj={p}"}) for p in rows[(number - 1) * 2:number * 2]]
        return {"page": SimpleNamespace(css=lambda selector: links)}

    def detail(url, **kwargs):
        transport.wait(url)
        if url.rsplit("=", 1)[-1] in {str(number) for number in broken}:
            raise RuntimeError("HTTP 500")
        transport.note_status(200)
        return {"page": SimpleNamespace(status=200, html_content="<html></html>"), "url": url, "uuid": "u",
                "timestamp": "t", "cookies": []}

    def route(page_data, site_key=None):
        return {"uuid": "u", "title": "标题", "publish_date": "2026-11-01", "markdown": "# 标题\n\n正文。",
                "parse_method": "css_extract", "attachment_links": [], "extra": {}, "source_url": page_data["url"],
                "source_site": site_key}

    monkeypatch.setattr(pagination, "fetch_page", list_page)
    monkeypatch.setattr(site_crawler, "fetch_page", detail)
    monkeypatch.setattr(site_crawler, "route_webpage", route)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")


def read_chictr(records=100, continuation=None):
    return read_public(FetchRequest(source_id="chictr", query=CHICTR, max_records=records, continuation=continuation))


def test_bottom_with_unread_a_list_read_to_its_end_reports_the_bottom_though_one_item_was_unread(monkeypatch, tmp_path):
    list_site(monkeypatch, tmp_path, [1, 2, 3], broken={2})
    got = read_chictr()
    assert got["stop_reason"] == "items_unread" and got["error"]["code"] == "items_unread"
    assert got["upstream_pagination_exhausted"] is False and got["bottom_reached"] is True  # 翻过了最后一页
    assert [item["url"] for item in got["unread_items"]] == ["https://www.chictr.org.cn/showproj.html?proj=2"]
    assert len(got["records"]) == 2 and got["rows_listed"] == 3 and got["next_continuation"] is None


def test_bottom_with_unread_a_read_that_ran_out_of_budget_before_the_end_is_not_the_bottom(monkeypatch, tmp_path):
    list_site(monkeypatch, tmp_path, [1, 2, 3], broken={1})
    got = read_chictr(records=1)
    assert got["stop_reason"] == "record_budget" and got["bottom_reached"] is False
    assert got["upstream_pagination_exhausted"] is False and len(got["unread_items"]) == 1
    assert got["next_continuation"] is not None


def test_bottom_with_unread_a_clean_list_reports_both_flags_and_a_failed_read_neither(monkeypatch, tmp_path):
    list_site(monkeypatch, tmp_path, [1, 2, 3])
    got = read_chictr()
    assert got["upstream_pagination_exhausted"] is True and got["bottom_reached"] is True
    list_site(monkeypatch, tmp_path, [])
    empty = read_chictr()
    assert empty["error"]["code"] == "list_empty" and empty["bottom_reached"] is False


# ---- 按网址规律翻页的列表：rows_listed ---------------------------------------------------------------------------


def test_rows_listed_a_url_pattern_list_counts_every_row_it_walked(monkeypatch, tmp_path):
    list_site(monkeypatch, tmp_path, [1, 2, 3, 4, 5])
    got = read_chictr()
    assert got["rows_listed"] == 5 and len(got["records"]) == 5 and got["upstream_pagination_exhausted"] is True


class _Row:
    def __init__(self, href, day):
        self.href, self.day = href, day

    def css(self, selector):
        return [SimpleNamespace(attrib={"href": self.href})]

    def get_all_text(self, strip=True):
        return f"标题 {self.day}"


def nmpa_law(monkeypatch, tmp_path):
    """药品法规文件栏目（nmpa，路径翻页 index.html / index_1.html，列表带日期）：第 1 页 5 行（一个外站链接、一个别栏、一个重复文章），
    第 2 页一行新的和一行 2014 年以前的，第 3 页 404。"""
    law = "https://www.nmpa.gov.cn/xxgk/fgwj/gzwj/gzwjyp/"
    pages = {
        "index.html": [_Row(law + "20261111000000001.html", "2026-11-11"),
                       _Row("https://www.cde.org.cn/main/news/viewInfoCommon/abc", "2026-11-10"),
                       _Row("https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/20261111000000009.html", "2026-11-10"),
                       _Row("https://www.nmpa.gov.cn/xxgk/fgwj/xzhgfxwj/20261111000000001.html", "2026-11-09"),
                       _Row(law + "20261108000000002.html", "2026-11-08")],
        "index_1.html": [_Row(law + "20261107000000003.html", "2026-11-07"),
                         _Row(law + "20131107000000004.html", "2013-11-07")],
    }

    def list_page(url, **kwargs):
        name = url.rsplit("/", 1)[1]
        if name not in pages:
            raise RuntimeError("HTTP 404")
        return {"page": SimpleNamespace(css=lambda selector: pages[name])}

    list_site(monkeypatch, tmp_path, [])
    monkeypatch.setitem(site_crawler.SITE_PROFILES["nmpa"], "continuation_links", lambda page: [])  # 替身页面没有多页文章的子页
    monkeypatch.setattr(pagination, "fetch_page", list_page)
    monkeypatch.setattr(site_crawler, "_article_record", lambda site, key: None)  # 不连库：库里没有这些文章


def read_nmpa(records=100, continuation=None):
    return read_public(FetchRequest(source_id="nmpa", query=NMPA_LAW, max_records=records, continuation=continuation))


def test_rows_listed_nmpa_counts_the_skipped_rows_too_and_not_the_ones_older_than_the_history(monkeypatch, tmp_path):
    nmpa_law(monkeypatch, tmp_path)
    got = read_nmpa()
    assert [item["reason"] for item in got["skipped_items"]] == ["off_site_link", "outside_column", "duplicate_article"]
    assert len(got["records"]) == 3 and got["rows_listed"] == 6  # 6 行：3 篇读了、3 行跳过；2014 年以前的那行不在要读的范围里
    assert got["upstream_pagination_exhausted"] is True


def test_rows_listed_the_segments_of_a_resumed_read_add_up_to_the_list_without_counting_a_row_twice(monkeypatch, tmp_path):
    nmpa_law(monkeypatch, tmp_path)
    first = read_nmpa(records=2)  # 读满两篇：第 1 页读完，第 2 页的新文章归下一段
    assert first["stop_reason"] == "record_budget" and first["rows_listed"] == 5
    second = read_nmpa(continuation=FetchContinuation(**first["next_continuation"]))
    assert second["rows_listed"] == 1 and second["upstream_pagination_exhausted"] is True
    assert first["rows_listed"] + second["rows_listed"] == 6
    assert len(first["records"]) + len(second["records"]) == 3
    assert not any(isinstance(value, ArchiveRecord) and value.source_record_id.endswith("3.html")
                   for value in first["records"])  # 第 2 页那篇没有在第一段里读
    assert plates.by_watch()["nmpa-fgwj"]["total_from"] == "pages"  # 对账靠这几段 rows_listed 之和
