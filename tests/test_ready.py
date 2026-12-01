"""M39：全修好闸门 ops/ready.py（头、深、稳三连）和 ops/recollect.py 的门（R4）。
不连库、不联网：读一段（ops/read_leg.py 的 read_one_leg）换成按顺序回话的替身，每个用例看三连读了几次、读的是哪里、判成什么。
名字里带 gate / not_ready 的是 R4 的门；dup_across_segments 的用例在 tests/test_dup_across_segments.py。"""

import json
import os
from types import SimpleNamespace

import pytest

from fetch import catalog, plates, site_crawler
from fetch.pagination import BasePaginationDriver, JsClickDriver
from ops import preflight, read_leg, ready, recollect
from store import records


def watch_of(watch_id):
    return next(w for w in catalog.WATCHES if w["id"] == watch_id)


def leg(adopted=5, new=None, state="completed", error=None, requests=4, status=None, **cover):
    """一段的结果 {state, error, coverage}；new 不给，新增版本数等于读到的条数。"""
    return {"state": state, "error": error,
            "coverage": {"requests": requests, "http_status": {"200": requests} if status is None else status,
                         "adopted_count": adopted, "new_version_count": adopted if new is None else new, **cover}}


AGAIN = leg(new=0)  # 稳：原样再读一遍，没有新版本
MORE = {"next_continuation": {"cursor": json.dumps({"i": 5, "a": 0, "p": 0}), "read_count": 5}}  # 头没读到底


class Reads:
    """read_leg.read_one_leg 的替身：按顺序回 queue 里的结果（异常就抛），请求记在 seen。"""

    def __init__(self):
        self.queue, self.seen = [], []

    def __call__(self, request):
        self.seen.append(request)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def cursor(self, n):
        return json.loads(self.seen[n].continuation.cursor)


@pytest.fixture
def reads(monkeypatch):
    fake = Reads()
    monkeypatch.setattr(read_leg, "read_one_leg", fake)
    return fake


# ---- 头 ----------------------------------------------------------------------------------------------------------


def test_head_failed_stops_the_entry_and_the_row_has_the_nine_keys_and_the_three_lists(reads):
    reads.queue = [leg(adopted=0, state="failed", error={"code": "source_read_failed", "message": "x"}, requests=2)]
    row = ready.check_entry(watch_of("cde-policy"))
    assert list(row) == ["watch_id", "head", "deep", "again", "requests", "http_status", "seconds", "ok", "error",
                         "head_attachment_gaps", "again_new_records", "again_changed"]  # 后三个是清单（M39-R2），没有就是空的
    assert (row["head_attachment_gaps"], row["again_new_records"], row["again_changed"]) == ([], [], [])
    assert (row["head"], row["deep"], row["again"], row["ok"]) == (False, False, False, False)
    assert row["error"] == "head_failed: source_read_failed" and row["requests"] == 2 and len(reads.seen) == 1
    assert row["http_status"] == {"200": 2}


def test_head_reads_nothing_is_a_failure_but_a_zero_row_tab_the_site_says_so_passes(reads):
    reads.queue = [leg(adopted=0)]
    assert ready.check_entry(watch_of("cde-policy"))["error"] == "head_no_records"
    reads.queue = [leg(adopted=0, source_total=0, requests=2), leg(adopted=0, new=0, requests=2)]  # 头、稳；深直接过
    row = ready.check_entry(watch_of("cde-gs-yx-ni"))
    assert (row["head"], row["deep"], row["again"], row["ok"], row["error"]) == (True, True, True, True, None)
    assert len(reads.seen) == 3 and row["requests"] == 4  # 第一个用例读了 1 次，这个入口读了 2 次


def test_head_page_size_mismatch_prints_both_numbers(reads):
    reads.queue = [leg(first_page_rows=8, source_total=655)]
    row = ready.check_entry(watch_of("cde-zdyz"))  # 站点配置 page_size 是 10
    assert row["head"] is False and row["ok"] is False and row["error"].startswith("page_size_mismatch")
    assert json.loads(row["error"].split(" ", 1)[1]) == {"page_size": 10, "first_page_rows": 8}
    assert len(reads.seen) == 1

def test_head_page_size_is_not_checked_when_the_config_has_none_or_the_first_page_was_not_read(reads):
    reads.queue = [leg(first_page_rows=7, source_total=3), AGAIN]  # fda-press 的配置里没有 page_size
    assert ready.check_entry(watch_of("fda-press"))["ok"] is True
    reads.queue = [leg(source_total=3), AGAIN]  # 配置有 page_size（cde-zdyz），这一段没有 first_page_rows
    assert ready.check_entry(watch_of("cde-zdyz"))["ok"] is True


# ---- 深 ----------------------------------------------------------------------------------------------------------


def test_deep_page_is_80_percent_of_the_pages():
    assert ready.deep_page(655, 10) == 52  # 66 页 × 0.8 = 52.8，向下取整
    assert ready.deep_page(12, 10) == 1 and ready.deep_page(5, 50) == 1 and ready.deep_page(20000, 50) == 320
    assert ready.deep_page(100, 25) == 3  # 4 页 × 0.8 = 3.2
    assert ready.deep_page(101, 25) == 4  # 5 页 × 0.8 = 4（整数，不因浮点少 1）


def test_deep_at_80_percent_of_the_total_uses_the_config_page_size_and_the_page_style_position(reads):
    reads.queue = [leg(source_total=655, first_page_rows=10, **MORE), leg(adopted=3, list_requests=3), AGAIN]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert row["ok"] is True and len(reads.seen) == 3
    assert reads.seen[1].max_records == 3 and reads.cursor(1)["page"] == 51 and reads.cursor(1)["row"] == 0  # 第 52 页，从 0 数是 51
    assert reads.seen[0].continuation is None and reads.seen[2].continuation is None  # 头和稳都是从头读，请求一样
    assert reads.seen[0] == reads.seen[2] and reads.seen[0].max_records == 5


def test_deep_without_page_size_in_the_config_uses_the_first_page_rows_the_head_recorded():
    assert ready.rows_per_page("fda_press", "pages", {"first_page_rows": 20}) == 20  # 配置没有 page_size：用头记下的
    assert ready.rows_per_page("cde", "pages", {"first_page_rows": 20}) == 50  # 配置有，以配置为准
    pages, probing = ready.deep_pages("fda_press", "pages", {"source_total": 117, "first_page_rows": 20})
    assert (pages, probing) == ([4], False)  # 6 页 × 0.8 = 4.8 → 第 4 页


def test_deep_page_never_goes_past_the_last_page_the_pager_shows():
    assert ready.deep_pages("cde_zdyz", "pages", {"source_total": 655, "last_page": 40}) == ([40], False)
    assert ready.deep_pages("nmpa", "pages", {"last_page": 10}) == ([8, 4, 2], True)  # 没有总数：不试比最后一页还大的
    assert ready.deep_pages("nmpa", "pages", {"last_page": 1}) == ([], True)  # 只有一页：没有可试的
    assert ready.deep_pages("nmpa", "pages", {}) == ([15, 8, 4, 2], True)


def test_deep_table_style_source_starts_at_a_row_of_the_page_of_50(reads):
    reads.queue = [leg(source_total=20000, **MORE), leg(adopted=3), AGAIN]
    assert ready.check_entry(watch_of("cde-xxgk-1-2018"))["ok"] is True
    assert reads.cursor(1) == {"i": 319 * 50, "a": 0, "p": 0}  # 400 页 × 0.8 = 第 320 页


def test_deep_without_a_total_takes_page_15_not_relying_on_page_size(reads):
    reads.queue = [leg(**MORE), leg(adopted=2), AGAIN]
    assert ready.check_entry(watch_of("nmpa-fgwj"))["ok"] is True
    assert reads.cursor(1)["page"] == 14 and reads.cursor(1)["row"] == 0  # 第 15 页，从 0 数是 14


def test_deep_without_a_total_probes_page_15_then_8_4_2_and_takes_the_first_one_it_can_turn_to(reads):
    reads.queue = [leg(**MORE), leg(adopted=0, state="failed", error={"code": "list_empty", "message": "x"}), leg(adopted=0),
                   leg(adopted=2), AGAIN]  # 第 15 页 list_empty、第 8 页读到 0 条、第 4 页读到了
    row = ready.check_entry(watch_of("nmpa-fgwj"))
    assert row["ok"] is True and (row["head"], row["deep"], row["again"]) == (True, True, True) and len(reads.seen) == 5
    assert [reads.cursor(n)["page"] for n in (1, 2, 3)] == [14, 7, 3]  # 第 15、8、4 页，从 0 数


def test_deep_without_a_total_and_with_no_page_to_turn_to_is_a_single_page_and_passes(reads):
    reads.queue = [leg(**MORE)] + [leg(adopted=0, state="failed", error={"code": "list_empty", "message": "x"})] * 4 + [AGAIN]
    row = ready.check_entry(watch_of("nmpa-fgwj"))
    assert row["ok"] is True and row["error"] is None and len(reads.seen) == 6  # 头、四次试探、稳；不再记 deep_position_unavailable
    assert [reads.cursor(n)["page"] for n in (1, 2, 3, 4)] == [14, 7, 3, 1]
    reads.queue = [leg(**MORE, last_page=1), AGAIN]  # 控件上只有一页：一次试探都不发
    assert ready.check_entry(watch_of("nmpa-fgwj"))["ok"] is True and len(reads.seen) == 8


def test_deep_probe_failing_for_another_reason_is_a_failure(reads):
    reads.queue = [leg(**MORE), leg(adopted=0, state="failed", error={"code": "source_read_failed", "message": "x"})]
    assert ready.check_entry(watch_of("nmpa-fgwj"))["error"] == "deep_failed: source_read_failed"

def test_deep_is_passed_without_reading_when_the_site_has_fewer_than_5_rows(reads):
    reads.queue = [leg(source_total=4), AGAIN]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is True and len(reads.seen) == 2
    reads.queue = [leg(source_total=5, **MORE), leg(adopted=3), AGAIN]  # 5 条不算"不到 5 条"
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["ok"] is True and len(reads.seen) == 5
    reads.queue = [leg(adopted=3, upstream_pagination_exhausted=True, rows_listed=3), AGAIN]  # 没报总数，头已读到底、只有 3 行
    assert ready.check_entry(watch_of("nmpa-fgwj"))["ok"] is True and len(reads.seen) == 7


def test_deep_list_requests_over_five_fails_and_five_passes(reads):
    reads.queue = [leg(source_total=655, first_page_rows=10, **MORE), leg(adopted=3, list_requests=6)]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert row["deep"] is False and row["error"] == "deep_list_requests_over: 6 > 5" and len(reads.seen) == 2
    reads.queue = [leg(source_total=655, **MORE), leg(adopted=3, list_requests=5), AGAIN]  # 选年度点查询的入口是 4，照实算
    assert ready.check_entry(watch_of("cde-zdyz"))["ok"] is True


def test_head_pager_capped_prints_the_three_numbers_and_is_only_judged_when_all_are_known(reads):
    reads.queue = [leg(source_total=3807, first_page_rows=10, last_page=200)]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert row["head"] is False and row["error"].startswith("pager_capped")
    assert json.loads(row["error"].split(" ", 1)[1]) == {"total": 3807, "page_size": 10, "last_page": 200}
    reads.queue = [leg(source_total=3807, first_page_rows=50, last_page=77, **MORE), leg(adopted=3), AGAIN]
    assert ready.check_entry(watch_of("cde-work"))["ok"] is True  # cde 每页 50 条，77 页刚好
    reads.queue = [leg(source_total=3807, first_page_rows=10, **MORE), leg(adopted=3), AGAIN]  # 没有 last_page：不判
    assert ready.check_entry(watch_of("cde-zdyz"))["ok"] is True


def test_head_pager_capped_from_the_read_layer_is_passed_through_with_its_numbers(reads):
    message = 'pager_capped {"total": 3807, "page_size": 10, "last_page": 200}'
    reads.queue = [leg(adopted=0, state="failed", error={"code": "pager_capped", "message": message})]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert row["error"] == message and row["head"] is False


def test_deep_reads_nothing_or_fails_is_a_failure(reads):
    reads.queue = [leg(source_total=655, **MORE), leg(adopted=0)]
    assert ready.check_entry(watch_of("cde-zdyz"))["error"] == "deep_no_records"
    reads.queue = [leg(source_total=655, **MORE), leg(adopted=0, state="failed", error={"code": "source_read_failed"})]
    assert ready.check_entry(watch_of("cde-zdyz"))["error"] == "deep_failed: source_read_failed"


def test_deep_three_legs_in_a_row_for_the_api_and_window_sources(reads):
    for watch_id in ("ct-drug-trials", "fda-crl", "fda-enforcement"):
        reads.seen.clear()
        reads.queue = [leg(requests=1, **MORE)] + [leg(adopted=3, requests=1, next_continuation={
            "cursor": json.dumps({"i": 5 + 3 * n}), "read_count": 8 + 3 * n}) for n in range(1, 4)] + [AGAIN]
        row = ready.check_entry(watch_of(watch_id))
        assert row["ok"] is True and len(reads.seen) == 5, watch_id  # 头、3 段、稳
        assert [json.loads(r.continuation.cursor)["i"] for r in reads.seen[1:4]] == [5, 8, 11]  # 一段接着一段，接着头的位置
        assert all(r.max_records == 3 for r in reads.seen[1:4])


def test_deep_three_legs_each_leg_over_two_requests_fails_and_a_finished_head_has_nothing_deeper(reads):
    reads.queue = [leg(requests=1, **MORE), leg(adopted=3, requests=3, **MORE)]
    row = ready.check_entry(watch_of("fda-enforcement"))
    assert row["deep"] is False and row["error"].startswith("deep_leg_requests_over") and len(reads.seen) == 2
    reads.queue = [leg(adopted=2, requests=1, upstream_pagination_exhausted=True), AGAIN]  # 头读到底了：没有更深的
    assert ready.check_entry(watch_of("fda-enforcement"))["ok"] is True and len(reads.seen) == 4
    reads.queue = [leg(requests=1, **MORE), leg(adopted=0, requests=1, **MORE), leg(adopted=0, requests=1, **MORE),
                   leg(adopted=0, requests=1)]
    assert ready.check_entry(watch_of("fda-enforcement"))["error"] == "deep_no_records"


# ---- 稳 ----------------------------------------------------------------------------------------------------------


def test_again_failed_read_is_again_failed_and_the_first_two_steps_stay_true(reads):
    reads.queue = [leg(source_total=3), leg(adopted=5, new=2)]  # 新增版本数不再单独判失败（M39-R1 稳 改写），见 again_rule 的用例
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["ok"] is True
    reads.queue = [leg(source_total=3), leg(adopted=5, state="failed", error={"code": "source_read_failed"})]
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["error"] == "again_failed: source_read_failed"


def test_items_unread_does_not_fail_a_leg_but_another_error_in_a_partial_one_does(reads):
    unread = {"code": "items_unread", "message": "有 1 条读不到"}
    reads.queue = [leg(source_total=3, state="partial", error=unread), leg(new=0, state="partial", error=unread)]
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["ok"] is True
    reads.queue = [leg(source_total=3, state="partial", error={"code": "site_down", "message": "x"})]
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["error"] == "head_failed: site_down"


# ---- 状态码、请求上限 -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["412", "403"])
def test_412_or_403_anywhere_fails_the_entry_and_stops_reading(reads, code):
    reads.queue = [leg(source_total=3, status={"200": 3, code: 1}, requests=4)]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is False and row["head"] is False and row["error"] == f"blocked_http_{code}"
    assert row["http_status"] == {"200": 3, code: 1} and len(reads.seen) == 1  # 不再往下读，也没有重试


def test_a_403_in_the_deep_step_fails_the_entry_even_though_the_leg_read_something(reads):
    reads.queue = [leg(source_total=655, **MORE), leg(adopted=3, status={"200": 2, "403": 1})]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert (row["head"], row["deep"], row["ok"], row["error"]) == (True, False, False, "blocked_http_403")


def test_202_is_not_an_error_and_not_a_success_it_is_only_recorded(reads):
    reads.queue = [leg(source_total=3, status={"202": 1, "200": 2}), leg(new=0, status={"202": 1, "200": 1})]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is True and row["http_status"] == {"200": 3, "202": 2}  # 三连各段合计，如实记
    reads.queue = [leg(source_total=3, status={"202": 2}), leg(new=0, status={"202": 2})]  # 只有 202，没有 200：没有成功响应
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is False and row["error"] == "no_success_response" and row["http_status"] == {"202": 4}


def test_other_non_2xx_codes_do_not_fail_by_themselves(reads):
    reads.queue = [leg(source_total=3, status={"200": 5, "404": 2, "500": 1, "error": 1}), AGAIN]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is True and row["http_status"]["404"] == 2


def test_too_many_requests_over_40_in_total_fails_and_stops(reads):
    reads.queue = [leg(source_total=655, requests=20, **MORE), leg(adopted=3, requests=21), AGAIN]
    row = ready.check_entry(watch_of("cde-zdyz"))
    assert row["error"] == "too_many_requests" and row["requests"] == 41 and row["ok"] is False
    assert (row["head"], row["deep"], row["again"]) == (True, False, False) and len(reads.seen) == 2
    reads.queue = [leg(source_total=655, requests=20, **MORE), leg(adopted=3, requests=10), leg(new=0, requests=10)]
    row = ready.check_entry(watch_of("cde-zdyz"))  # 刚好 40 次不算超
    assert row["ok"] is True and row["requests"] == 40


def test_a_read_that_raises_is_a_failed_entry_not_a_crash(reads):
    reads.queue = [RuntimeError("连不上 https://x.invalid/a?token=abc")]
    row = ready.check_entry(watch_of("cde-policy"))
    assert row["ok"] is False and row["error"].startswith("exception: RuntimeError") and "abc" not in row["error"]


# ---- 命令：拒绝、输出、结果文件、--watch --------------------------------------------------------------------------


@pytest.fixture
def cmd(monkeypatch, tmp_path, capsys):
    """跑 ready.main：环境是 fabric_check，自检通过，结果存到临时目录；返回 (退出码, 打印的各行, 结果目录)。"""
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://u@h/fabric_check")
    monkeypatch.setenv("DATAFABRIC_FETCH_ENABLED", "false")
    monkeypatch.setattr(preflight, "check_watches", lambda: [])
    monkeypatch.setattr(recollect, "READY_DIR", tmp_path)

    def run(*argv):
        code = ready.main(list(argv))
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        return code, lines, tmp_path

    return run


@pytest.mark.parametrize("db", [None, "fabric", "fabric_x"])
def test_main_refuses_anything_but_fabric_check_before_touching_the_database(monkeypatch, capsys, db):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    if db:
        monkeypatch.setenv("FABRIC_DB", db)
    monkeypatch.setattr(ready, "check_entry", lambda watch: pytest.fail("不许读"))
    assert ready.main(["--tier", "must"]) == 2
    assert capsys.readouterr().out.strip().splitlines()[-1] == '{"error": "FABRIC_DB_must_be_fabric_check"}'


def test_main_refuses_a_connection_that_is_not_the_check_database(monkeypatch, capsys):
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://u@h/fabric")
    assert ready.main(["--tier", "must"]) == 2
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"error": "FABRIC_DB_mismatch"}


def test_main_preflight_not_passing_exits_before_any_request(monkeypatch, cmd):
    monkeypatch.setattr(preflight, "check_watches", lambda: [{"watch_id": "x", "ok": False}])
    monkeypatch.setattr(ready, "check_entry", lambda watch: pytest.fail("不许读"))
    code, lines, _ = cmd("--tier", "must")
    assert code == 1 and lines[-1] == {"error": "preflight_failed", "bad": 1}


def test_main_tier_must_prints_one_row_per_entry_then_the_summary_and_saves_the_result_file(monkeypatch, cmd):
    seen = []

    def check(watch):
        seen.append(watch["id"])
        ok = watch["id"] != "cde-policy"
        return {"watch_id": watch["id"], "head": ok, "deep": ok, "again": ok, "requests": 3, "http_status": {"200": 3},
                "seconds": 0.1, "ok": ok, "error": None if ok else "head_failed: x"}

    monkeypatch.setattr(ready, "check_entry", check)
    code, lines, directory = cmd("--tier", "must")
    must = [item["watch_id"] for item in plates.load()["plates"] if item["tier"] == "must"]
    assert seen == must and len(must) == 32  # 清单里必采档的每个入口，按清单的先后，一个一个来
    assert [line["watch_id"] for line in lines[:-1]] == must
    summary = lines[-1]
    assert list(summary) == ["tier", "entries", "ok", "failed", "ready"]
    assert summary == {"tier": "must", "entries": 32, "ok": 31, "failed": ["cde-policy"], "ready": False} and code == 1
    (path,) = directory.glob("ready-*.json")
    assert path.name[6:].count("-") == 1 and path.name.endswith(".json")  # ready-YYYYMMDD-HHMM.json
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert list(saved) == ["summary", "rows"] and saved["summary"] == summary and saved["rows"] == lines[:-1]


def test_main_ready_is_true_only_when_every_entry_passed(monkeypatch, cmd):
    monkeypatch.setattr(ready, "check_entry", lambda watch: {"watch_id": watch["id"], "ok": True})
    code, lines, directory = cmd("--tier", "must")
    assert code == 0 and lines[-1] == {"tier": "must", "entries": 32, "ok": 32, "failed": [], "ready": True}
    assert json.loads(next(directory.glob("ready-*.json")).read_text(encoding="utf-8"))["summary"]["ready"] is True


def test_main_an_entry_that_cannot_be_read_is_reported_false_and_stays_in_the_list(reads, cmd):
    reads.queue = [RuntimeError("被拒绝")] * 32
    code, lines, _ = cmd("--tier", "must")
    assert code == 1 and len(lines) == 33 and lines[-1]["entries"] == 32 and len(lines[-1]["failed"]) == 32
    assert lines[-1]["ready"] is False and all(line["ok"] is False for line in lines[:-1])


def test_main_watch_checks_one_plan_of_any_tier_and_names_the_summary_tier_after_it(reads, cmd):
    reads.queue = [leg(adopted=3, upstream_pagination_exhausted=True, rows_listed=3), AGAIN]
    code, lines, directory = cmd("--watch", "fda-press")  # 可采档
    assert code == 0 and [line["watch_id"] for line in lines[:-1]] == ["fda-press"]
    assert lines[-1] == {"tier": "watch:fda-press", "entries": 1, "ok": 1, "failed": [], "ready": True}
    (path,) = directory.glob("ready-*.json")
    assert path.name.endswith("-watch-fda-press.json")  # 不是必采档的结果：门不认


def test_main_watch_refuses_an_off_tier_or_unknown_plan_and_reads_nothing(monkeypatch, cmd):
    monkeypatch.setattr(ready, "check_entry", lambda watch: pytest.fail("不许读"))
    code, lines, directory = cmd("--watch", "who-recent")
    assert code == 2 and lines[-1] == {"error": "off_tier_watch", "watch_ids": ["who-recent"]}
    code, lines, _ = cmd("--watch", "no-such-plan")
    assert code == 2 and lines[-1] == {"error": "unknown_watch", "watch_ids": ["no-such-plan"]}
    assert list(directory.glob("ready-*.json")) == []


def test_main_tier_should_is_allowed_and_off_is_not_a_tier_of_the_three_in_a_row(monkeypatch, cmd):
    monkeypatch.setattr(ready, "check_entry", lambda watch: {"watch_id": watch["id"], "ok": True})
    code, lines, directory = cmd("--tier", "should")
    assert code == 0 and lines[-1]["entries"] == 6 and lines[-1]["tier"] == "should"
    assert next(directory.glob("ready-*.json")).name.endswith("-should.json")
    with pytest.raises(SystemExit):  # off 档的入口不在三连里
        cmd("--tier", "off")
    with pytest.raises(SystemExit):  # --tier 和 --watch 二选一，都不给也不行
        cmd()


# ---- R4 的门：ops/recollect.py 对正式库 -----------------------------------------------------------------------------


def put(directory, name, tier="must", ok=True):
    (directory / name).write_text(json.dumps({"summary": {"tier": tier, "entries": 1, "ok": 1, "failed": [], "ready": ok},
                                              "rows": []}), encoding="utf-8")


@pytest.fixture
def gate(monkeypatch, tmp_path):
    monkeypatch.setattr(recollect, "READY_DIR", tmp_path)
    return tmp_path


def test_gate_not_ready_when_there_is_no_result_file(gate):
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}


def test_gate_not_ready_when_the_latest_result_is_false(gate):
    put(gate, "ready-20261127-0900.json", ok=True)
    put(gate, "ready-20261128-0900.json", ok=False)  # 最近一份是 false：旧的 true 不算
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}


def test_gate_opens_when_the_latest_must_result_is_true_without_a_time_limit(gate):
    put(gate, "ready-20261127-0900.json", ok=False)
    put(gate, "ready-20200101-0000.json", ok=True)  # 名字里的时间最新的是上面那份（false）
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}
    put(gate, "ready-20200102-0000.json", ok=True)
    (gate / "ready-20261127-0900.json").unlink()
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) is None  # 很旧也行：不设时限


def test_gate_does_not_apply_to_the_check_database_or_when_no_database_is_given(gate):
    assert recollect.ready_refusal({"FABRIC_DB": "fabric_check"}) is None  # 没有任何结果文件，隔离库也不受限制
    assert recollect.ready_refusal({}) is None  # 没给库：由 db_refusal 先拒


def test_gate_not_ready_ignores_results_of_other_tiers_and_single_plans(monkeypatch, gate):
    put(gate, "ready-20261127-0900.json", ok=False)
    put(gate, "ready-20261128-0900-should.json", tier="should", ok=True)
    put(gate, "ready-20261128-0901-watch-fda-press.json", tier="watch:fda-press", ok=True)
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}  # 过了一个入口不等于必采档全修好
    only_other = gate / "other"
    only_other.mkdir()
    put(only_other, "ready-20261128-0900-should.json", tier="should", ok=True)
    monkeypatch.setattr(recollect, "READY_DIR", only_other)
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}


def test_gate_not_ready_when_the_latest_file_cannot_be_read(gate):
    put(gate, "ready-20261127-0900.json", ok=True)
    (gate / "ready-20261128-0900.json").write_text("{not json", encoding="utf-8")
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}


def test_gate_recollect_main_on_the_production_database_exits_3_before_connecting(monkeypatch, gate, capsys):
    monkeypatch.setenv("FABRIC_DB", "fabric")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://u@h/fabric")
    monkeypatch.setattr(preflight, "check_watches", lambda: pytest.fail("not_ready 要在这之前拒绝"))
    assert recollect.main(["cde-ftjpz"]) == 3
    assert capsys.readouterr().out.strip().splitlines()[-1] == '{"error": "not_ready"}'
    put(gate, "ready-20261127-0900.json", ok=False)
    assert recollect.main(["cde-ftjpz"]) == 3


def test_gate_recollect_main_checks_the_database_name_before_the_gate(monkeypatch, gate, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert recollect.main(["cde-ftjpz"]) == 2  # 先是 FABRIC_DB 的检查，再是 not_ready
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"error": "FABRIC_DB_required"}


def test_gate_the_check_database_goes_past_the_gate_without_any_result_file(monkeypatch, gate, capsys):
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://u@h/fabric_check")
    monkeypatch.setattr(preflight, "check_watches", lambda: [{"watch_id": "x", "ok": False}])  # 过了门，到自检才停
    assert recollect.main(["cde-ftjpz"]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"error": "preflight_failed", "bad": 1}


# ---- 读取层的小改：第 1 页列出的行数 -------------------------------------------------------------------------------


class Listing(BasePaginationDriver):
    def __init__(self, pages):
        super().__init__("unlisted_site", {}, "https://x.invalid/list")
        self.listed = pages

    def _iter_list_pages(self):
        yield from self.listed

    def _extract_detail_urls(self, page):
        return page


def test_first_page_rows_is_the_number_of_rows_on_page_1_and_only_when_reading_from_page_1():
    driver = Listing([["a", "b", "c"], ["d"]])
    assert list(driver.iter_detail_urls()) == ["a", "b", "c", "d"] and driver.first_page_rows == 3
    deeper = Listing([["d", "e"]])
    deeper._from_page = 14  # 从第 15 页读起的一段：不记
    list(deeper.iter_detail_urls())
    assert deeper.first_page_rows is None


def test_first_page_rows_of_the_click_driver(monkeypatch):
    driver = JsClickDriver("unlisted_site", {}, "https://x.invalid/list")
    monkeypatch.setattr(JsClickDriver, "_stream", lambda self, crawl: iter([["u1", "u2"], ["u3"]]))
    assert list(driver.iter_detail_urls()) == ["u1", "u2", "u3"] and driver.first_page_rows == 2
    again = JsClickDriver("unlisted_site", {}, "https://x.invalid/list")
    again.resume_at(3)
    list(again.iter_detail_urls())
    assert again.first_page_rows is None


def test_first_page_rows_goes_into_the_read_result_and_the_receipt():
    driver = SimpleNamespace(first_page_rows=20)
    reader = SimpleNamespace(records=[], driver=driver, rows_listed=5, anchor_lost=False, coverage=[], unread=[],
                             skipped=[], group=0)
    assert site_crawler._site_read_result(None, reader, True, "upstream_exhausted", None, None)["first_page_rows"] == 20
    reader.driver = None  # 不是列表网页站点：没有这一项（回执里也不记）
    assert site_crawler._site_read_result(None, reader, True, "upstream_exhausted", None, None)["first_page_rows"] is None
    assert "first_page_rows" in records.RECEIPT_COUNTS


# ---- R8：选每页条数、翻页器上限 -----------------------------------------------------------------------------------


def test_page_size_config_cde_is_50_and_selected_before_reading_while_zdyz_stays_10():
    from fetch.site_profiles import SITE_PROFILES

    assert SITE_PROFILES["cde"]["page_size"] == 50 and SITE_PROFILES["cde"]["select_page_size"] == "50"
    assert SITE_PROFILES["cde_zdyz"]["page_size"] == 10 and "select_page_size" not in SITE_PROFILES["cde_zdyz"]
    assert SITE_PROFILES["nmpa"]["page_size"] == 20


def test_page_size_is_selected_in_the_control_and_the_list_is_awaited_before_anything_else(monkeypatch):
    from fetch import transport
    from fetch.site_profiles import SITE_PROFILES

    calls = []
    select = SimpleNamespace(is_visible=lambda: True, select_option=lambda value: calls.append(("select", value)))
    page = SimpleNamespace(
        query_selector_all=lambda selector: [select] if selector == ".layui-laypage .layui-laypage-limits select" else [],
        wait_for_function=lambda script, timeout: calls.append(("wait_list", script)),
        wait_for_timeout=lambda ms: calls.append(("wait_ms", ms)))
    monkeypatch.setattr(transport, "wait", lambda url: calls.append(("rate", url)))
    driver = JsClickDriver("cde", SITE_PROFILES["cde"], "https://www.cde.org.cn/main/news/listpage/x")
    driver.total = 3807
    driver._select_page_size(page, "div.news_item a")
    assert [call[0] for call in calls] == ["rate", "select", "wait_list"] and calls[1] == ("select", "50")
    assert ">= 50" in calls[2][1]  # 等列表换成 50 条
    zdyz = JsClickDriver("cde_zdyz", SITE_PROFILES["cde_zdyz"], "https://www.cde.org.cn/zdyz/listpage/x")
    calls.clear()
    zdyz._select_page_size(page, "a")
    assert calls == []  # cde_zdyz 不动


def test_page_size_is_selected_before_the_jump_to_the_recorded_page(monkeypatch):
    """续读位置里的页码是按每页 50 条的页：必须先选 50，再跳页。"""
    import sys
    import types
    from contextlib import contextmanager

    from fetch.site_profiles import SITE_PROFILES

    order = []
    page = SimpleNamespace(query_selector_all=lambda selector: [], query_selector=lambda selector: None,
                           wait_for_selector=lambda *a, **k: None, url="https://www.cde.org.cn/x")
    context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
    browser = SimpleNamespace(new_context=lambda **kw: context, close=lambda: None)

    @contextmanager
    def sync_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: browser))

    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    driver = JsClickDriver("cde", SITE_PROFILES["cde"], "https://www.cde.org.cn/main/news/listpage/x")
    driver.site_cfg = {k: v for k, v in SITE_PROFILES["cde"].items() if k != "entry_selector"}  # 没写条目选择器的老办法（写了的见 test_entry_destinations.py）
    monkeypatch.setattr(JsClickDriver, "_open", lambda self, pw: order.append("open"))
    monkeypatch.setattr(JsClickDriver, "_read_total", lambda self, pw: order.append("total") or 3807)
    monkeypatch.setattr(JsClickDriver, "_select_page_size", lambda self, pw, sel: order.append("select_page_size"))
    monkeypatch.setattr(JsClickDriver, "_read_last_page", staticmethod(lambda pw: order.append("last_page") or 77))
    monkeypatch.setattr(JsClickDriver, "_jump_to", lambda self, pw, sel, target: order.append(f"jump:{target}") or target)
    driver.resume_at(40)
    driver._playwright_crawl(lambda items: True)  # 跳过去以后这一页没有链接：读取收工
    assert order == ["open", "total", "select_page_size", "last_page", "jump:40"]
    assert driver.last_page == 77


def test_pager_capped_total_over_page_size_is_more_pages_than_the_pager_can_turn_to():
    from fetch.site_profiles import SITE_PROFILES
    from store.record_models import FabricError

    driver = JsClickDriver("cde_zdyz", SITE_PROFILES["cde_zdyz"], "https://x.invalid/")
    driver.total, driver.last_page = 3807, 200
    with pytest.raises(FabricError) as capped:
        driver._check_pager(10)
    assert capped.value.code == "pager_capped"
    assert json.loads(capped.value.message.split(" ", 1)[1]) == {"total": 3807, "page_size": 10, "last_page": 200}
    driver.total, driver.last_page = 3807, 77
    driver._check_pager(50)  # 77 页刚好
    driver.last_page = None
    driver._check_pager(10)  # 取不到最后一页：不判
    driver.total, driver.last_page = None, 200
    driver._check_pager(10)  # 没有总数：不判
    driver.total = 3807
    driver._check_pager(None)  # 没有每页条数：不判


def test_pager_capped_last_page_is_read_from_the_visible_pager_buttons_and_goes_into_the_receipt():
    def button(number, visible=True):
        return SimpleNamespace(is_visible=lambda: visible, get_attribute=lambda name: number)

    page = SimpleNamespace(query_selector_all=lambda selector: [button("1"), button("2"), button("77"), button("999", False),
                                                                 button(None), button("")])
    assert JsClickDriver._read_last_page(page) == 77
    assert JsClickDriver._read_last_page(SimpleNamespace(query_selector_all=lambda selector: [])) is None
    assert JsClickDriver._read_last_page(SimpleNamespace()) is None  # 页面替身没有这个方法：取不到，不判
    reader = SimpleNamespace(records=[], driver=SimpleNamespace(last_page=77), rows_listed=None, anchor_lost=False,
                             coverage=[], unread=[], skipped=[], group=0)
    assert site_crawler._site_read_result(None, reader, True, "upstream_exhausted", None, None)["last_page"] == 77
    assert "last_page" in records.RECEIPT_COUNTS


def test_head_page_size_first_page_may_be_the_whole_list_when_the_total_is_under_one_page(reads):
    reads.queue = [leg(source_total=2, first_page_rows=2), AGAIN]  # cde-other：站上总共 2 条，每页 50
    assert ready.check_entry(watch_of("cde-other"))["ok"] is True
    reads.queue = [leg(source_total=117, first_page_rows=40, **MORE)]
    row = ready.check_entry(watch_of("cde-policy"))
    assert row["error"].startswith("page_size_mismatch")
    assert json.loads(row["error"].split(" ", 1)[1]) == {"page_size": 50, "first_page_rows": 40}
    reads.queue = [leg(source_total=117, first_page_rows=50, **MORE), leg(adopted=3), AGAIN]
    assert ready.check_entry(watch_of("cde-policy"))["ok"] is True
    reads.queue = [leg(source_total=2, first_page_rows=3)]  # 总数 2 却列了 3 行：还是不对
    assert ready.check_entry(watch_of("cde-other"))["error"].startswith("page_size_mismatch")
    assert ready.page_size_error("cde", {"first_page_rows": 40}) is not None  # 没有总数：按 page_size 比


def fake_cde_page(monkeypatch, before, after, links):
    """选每页条数的替身页面：条目元素（div.news_item）选前 before 个、选后 after 个；匹配 list_item_selector 的链接只有 links 个。"""
    from fetch import transport

    state = {"entries": before, "waited": 0}

    def count(selector):
        return [object()] * (state["entries"] if selector == "div.news_item" else links)

    def select_option(value):
        state["entries"] = after

    def wait_for_function(script, timeout):
        state["waited"] += 1
        selector = script.split("querySelectorAll('")[1].split("')")[0]
        if len(count(selector)) < int(script.rsplit(">= ", 1)[1].split(" ")[0].split(",")[0]):
            raise TimeoutError("没等到")

    select = SimpleNamespace(is_visible=lambda: True, select_option=select_option)
    page = SimpleNamespace(
        query_selector_all=lambda selector: [select] if selector == ".layui-laypage .layui-laypage-limits select" else count(selector),
        wait_for_function=wait_for_function, wait_for_timeout=lambda ms: None)
    monkeypatch.setattr(transport, "wait", lambda url: None)
    return page, state


def test_page_size_waits_for_the_list_entries_not_for_the_links_that_match_the_item_selector(monkeypatch):
    from fetch.site_profiles import SITE_PROFILES

    link_selector = SITE_PROFILES["cde"]["list_item_selector"]
    driver = JsClickDriver("cde", SITE_PROFILES["cde"], "https://www.cde.org.cn/main/policy/listpage/x")
    driver.total = 117
    page, state = fake_cde_page(monkeypatch, before=10, after=50, links=40)  # 条目 50 个，匹配的链接只有 40 个：通过
    driver._select_page_size(page, link_selector)
    assert state["waited"] == 1
    page, _ = fake_cde_page(monkeypatch, before=10, after=10, links=40)  # 选完条目还是 10 个：没刷新，报错
    with pytest.raises(RuntimeError, match="没有刷新"):
        driver._select_page_size(page, link_selector)


def test_page_size_needs_no_wait_when_the_page_already_shows_all_the_entries(monkeypatch):
    from fetch.site_profiles import SITE_PROFILES

    driver = JsClickDriver("cde", SITE_PROFILES["cde"], "https://www.cde.org.cn/main/xxgk/listpage/x")
    driver.total = 2
    page, state = fake_cde_page(monkeypatch, before=2, after=2, links=2)  # 总共 2 条，选前已经是 2 条
    driver._select_page_size(page, "a")
    assert state["waited"] == 0


@pytest.mark.parametrize("wait_selector, expected", [("div.news_item", 50), (None, 44)])
def test_first_page_rows_of_a_click_list_counts_the_entry_elements_not_only_the_matching_links(monkeypatch, wait_selector, expected):
    """政策法规列表：第 1 页 50 个条目元素，其中 6 个链到别站、不匹配 list_item_selector，匹配的链接 44 个。
    有 wait_selector 数条目元素（50）；没有才数链接（44）。"""
    import sys
    import types
    from contextlib import contextmanager

    from fetch.site_profiles import SITE_PROFILES

    link_selector = SITE_PROFILES["cde"]["list_item_selector"]
    anchors = [SimpleNamespace(get_attribute=lambda name, n=n: f"/main/policy/view/{n}") for n in range(44)]

    def query_all(selector):
        return anchors if selector == link_selector else [object()] * 50

    page = SimpleNamespace(query_selector_all=query_all, query_selector=lambda selector: None,
                           wait_for_selector=lambda *a, **k: None, url="https://www.cde.org.cn/x")
    browser = SimpleNamespace(new_context=lambda **kw: SimpleNamespace(new_page=lambda: page, close=lambda: None),
                              close=lambda: None)

    @contextmanager
    def sync_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: browser))

    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    monkeypatch.setattr(JsClickDriver, "_open", lambda self, pw: None)
    monkeypatch.setattr(JsClickDriver, "_read_total", lambda self, pw: 117)
    monkeypatch.setattr(JsClickDriver, "_select_page_size", lambda self, pw, sel: None)
    monkeypatch.setattr(JsClickDriver, "_read_last_page", staticmethod(lambda pw: 3))
    driver = JsClickDriver("cde", SITE_PROFILES["cde"], "https://www.cde.org.cn/main/policy/listpage/x")
    driver.site_cfg = {k: v for k, v in SITE_PROFILES["cde"].items() if k != "entry_selector"}  # 没写条目选择器的老办法（写了的见 test_entry_destinations.py）
    driver.wait_sel = wait_selector
    urls = list(driver.iter_detail_urls())
    assert len(urls) == 44 and driver.first_page_rows == expected  # 交出的链接数不变，只有 first_page_rows 的来源变了


# ---- R4 的门只认必采整档的结果（must_only，11-27 补）---------------------------------------------------------------------


def test_gate_must_only_results_of_a_watch_or_another_tier_that_are_true_do_not_open_it_without_a_must_file(gate):
    """只有 --watch 或别的档的结果是 true、没有必采整档的结果：拒绝。"""
    put(gate, "ready-20261128-0900-watch-fda-press.json", tier="watch:fda-press", ok=True)
    put(gate, "ready-20261128-0901-should.json", tier="should", ok=True)
    put(gate, "ready-20261128-0902-may.json", tier="may", ok=True)
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}


def test_gate_must_only_a_true_must_file_stays_open_after_a_newer_false_watch_file(gate):
    """必采整档是 true、之后又有一份 --watch 的 false：放行（单个入口的结果关不上整道门）。"""
    put(gate, "ready-20261127-0900.json", ok=True)
    put(gate, "ready-20261128-0900-watch-cde-work.json", tier="watch:cde-work", ok=False)
    put(gate, "ready-20261128-0901-should.json", tier="should", ok=False)
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) is None


def test_gate_must_only_the_latest_is_by_the_time_in_the_file_name_not_by_the_modified_time(gate):
    """"最近"按文件名里的时间：名字里时间最晚的那份必采结果是 false，哪怕它的修改时间比另一份旧（文件拷贝过，修改时间就变了）；
    认哪一档只看文件里的 summary.tier，不看文件名（名字里写着 should 的文件，里面 tier 是 must，照认）。"""
    import os

    put(gate, "ready-20261128-0900.json", ok=False)
    put(gate, "ready-20261127-0900.json", ok=True)
    os.utime(gate / "ready-20261128-0900.json", (1_000_000_000, 1_000_000_000))  # 名字里时间最晚的那份，修改时间最旧
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) == {"error": "not_ready"}
    put(gate, "ready-20261129-0900-should.json", tier="must", ok=True)  # 档位看文件里的，不看名字
    assert recollect.ready_refusal({"FABRIC_DB": "fabric"}) is None


# ---- 稳的新判法、头的附件、完整日志（M39-R1、R2，11-27 第三次验收之后）------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    """闸门从库里取"这一段存下了哪些记录"（ops/ready.py · db_records）：单元测试不连库，用例要的话在结果里带 records。"""
    monkeypatch.setattr(ready, "db_records", lambda source, query: {})


P1, P2 = "https://x.invalid/p1", "https://x.invalid/p2"
A1, A2 = P1 + "#attachment=https://x.invalid/a1", P1 + "#attachment=https://x.invalid/a2"


def with_records(records, **kwargs):
    """一段的结果，带这一段存下的记录 {记录号: 版本号}（真的是闸门从库里查，单元测试直接给）。"""
    return {**leg(source_total=3, **kwargs), "records": records}


def att(record, status, parent=P1):
    return {"record_id": record, "url": record.split("#attachment=")[-1], "status": status, "parent_record_id": parent}


def run_pair(reads, head, again):
    reads.queue = [head, again]
    return ready.check_entry(watch_of("cde-gs-tp-ni"))


def test_again_rule_a_record_the_head_stored_that_comes_out_as_a_new_version_fails_and_is_listed(reads):
    row = run_pair(reads, with_records({P1: "v1"}), with_records({P1: "v2"}, new=1))
    assert (row["again"], row["ok"], row["error"]) == (False, False, "again_changed: 1") and row["again_changed"] == [P1]


def test_again_rule_a_new_page_the_head_never_read_passes_and_is_listed_as_not_in_head(reads):
    row = run_pair(reads, with_records({P1: "v1"}), with_records({P1: "v1", P2: "v9"}, new=1))
    assert row["ok"] is True and row["again_changed"] == []
    assert row["again_new_records"] == [{"record_id": P2, "kind": "page", "why": "not_in_head"}]


def test_again_rule_an_attachment_the_head_had_a_gap_for_and_the_again_stored_passes_as_head_gap(reads):
    head = with_records({P1: "v1", A2: "v2"}, attachment_coverage=[att(A1, "download_failed"), att(A2, "stored")])
    row = run_pair(reads, head, with_records({P1: "v1", A2: "v2", A1: "v3"}, new=1))
    assert row["ok"] is True and row["again_new_records"] == [{"record_id": A1, "kind": "attachment", "why": "head_gap"}]
    assert row["head_attachment_gaps"] == [{"url": "https://x.invalid/a1", "status": "download_failed", "parent": P1}]
    # 哪一类缺口都算：头里额度用完没轮到的（not_attempted）、超大小的（too_large），稳里存上了，一样是 head_gap
    for status in ("not_attempted", "too_large"):
        head = with_records({P1: "v1", A2: "v2"}, attachment_coverage=[att(A1, status), att(A2, "stored")])
        row = run_pair(reads, head, with_records({P1: "v1", A2: "v2", A1: "v3"}, new=1))
        assert row["ok"] is True and row["again_new_records"][0]["why"] == "head_gap"


def test_again_rule_an_attachment_of_a_page_the_head_read_that_the_head_neither_stored_nor_gave_a_gap_fails(reads):
    head = with_records({P1: "v1", A2: "v2"}, attachment_coverage=[att(A2, "stored")])
    row = run_pair(reads, head, with_records({P1: "v1", A2: "v2", A1: "v3"}, new=1))
    assert (row["ok"], row["error"]) == (False, "again_changed: 1") and row["again_changed"] == [A1] and row["again_new_records"] == []


def test_again_rule_not_one_of_the_heads_records_read_again_fails_as_no_overlap(reads):
    row = run_pair(reads, with_records({P1: "v1"}), with_records({P2: "v2"}, new=1))
    assert (row["again"], row["error"]) == (False, "again_no_overlap")
    assert row["again_new_records"] == [{"record_id": P2, "kind": "page", "why": "not_in_head"}]


def test_again_rule_an_attachment_of_a_page_the_head_did_not_read_is_not_in_head_too(reads):
    other = P2 + "#attachment=https://x.invalid/b1"
    row = run_pair(reads, with_records({P1: "v1"}), with_records({P1: "v1", P2: "v2", other: "v3"}, new=2))
    assert row["ok"] is True and {item["record_id"]: item["kind"] for item in row["again_new_records"]} == {P2: "page", other: "attachment"}


def test_head_attachments_every_attachment_the_head_tried_failed_fails_the_head_and_lists_the_gaps(reads):
    cover = {"attachment_coverage": [att(A1, "download_failed"), att(A2, "not_a_file")]}
    reads.queue = [with_records({P1: "v1"}, **cover)]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert (row["head"], row["error"], row["ok"]) == (False, "head_attachments_failed", False)
    assert [(g["url"], g["status"], g["parent"]) for g in row["head_attachment_gaps"]] == [
        ("https://x.invalid/a1", "download_failed", P1), ("https://x.invalid/a2", "not_a_file", P1)]
    # 额度用完没轮到的、超大小的不算"下过"，也不算失败类缺口：头照常过，清单是空的
    reads.queue = [with_records({P1: "v1"}, attachment_coverage=[att(A1, "not_attempted"), att(A2, "too_large")]), AGAIN]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["head"] is True and row["head_attachment_gaps"] == []


def test_head_attachments_some_stored_and_some_failed_still_passes_and_lists_the_gaps(reads):
    cover = {"attachment_coverage": [att(A1, "download_failed"), att(A2, "stored")]}
    reads.queue = [with_records({P1: "v1", A2: "v2"}, **cover), with_records({P1: "v1", A2: "v2"}, new=0)]
    row = ready.check_entry(watch_of("cde-gs-tp-ni"))
    assert row["ok"] is True and [g["status"] for g in row["head_attachment_gaps"]] == ["download_failed"]
    reads.queue = [with_records({P1: "v1"}, attachment_coverage=[att(A1, "attachment_timeout")])]  # 下到点没完的缺口也是失败类
    assert ready.check_entry(watch_of("cde-gs-tp-ni"))["error"] == "head_attachments_failed"


def test_ready_log_the_whole_log_is_kept_next_to_the_result_file_under_the_same_name(monkeypatch, cmd):
    def check(watch):
        os.write(2, "读取层的一行日志\n".encode())  # 进程的 stderr（loguru、scrapling、浏览器子进程写的地方）也要留下
        return {"watch_id": watch["id"], "ok": True, "head_attachment_gaps": [], "again_new_records": [], "again_changed": []}

    monkeypatch.setattr(ready, "check_entry", check)
    code, lines, directory = cmd("--watch", "cde-zdyz")
    (result,) = directory.glob("ready-*.json")
    log = result.with_suffix(".log")
    assert log.exists() and log.stat().st_size > 0
    text = log.read_text(encoding="utf-8")
    assert "读取层的一行日志" in text and '"watch_id": "cde-zdyz"' in text and '"ready": true' in text
