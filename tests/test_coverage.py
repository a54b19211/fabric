"""M35：盘子清单（fetch/plates.json）和计划一一对应、按入口对账表（fetch/coverage.py、ops/coverage.py）、档位管开关、
recollect 拒绝 off 档、source-health 不再带按来源对账的三项。不连库、不出网：库换成桩。"""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import fabric as api
from fetch import catalog, coverage, deadlinks, plates, reconcile, source_refresh
from fetch.source_refresh import SourceWatch, _key, _segment_done, scheduled_watches
from ops import coverage as coverage_cli
from ops import recollect
from store.record_models import FabricError

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
ENTRY = "https://www.nmpa.gov.cn/xxgk/zhqyj/index.html"
TIER_COUNTS = {"must": 32, "should": 6, "may": 27, "off": 3}


def row(**given):
    """build_row 的一行；默认是读到过底、站上 100、库里 100 的 must 入口。"""
    plate = {"tier": "must", "total_from": "site", "tolerance": 0, **given.pop("plate", {})}
    state = {"state": "idle", "source_total": 100, "bottom_reached_at": "2026-11-25T00:00:00+00:00",
             **given.pop("state", {})}
    return coverage.build_row("w", plate, state, given.pop("stored", 100), given.pop("tally", None),
                              given.pop("official", None))


# ——清单和计划——


def test_the_plates_file_and_the_watches_match_one_to_one():
    found = plates.lint()
    assert found["watches"] == found["in_plates"] == len(catalog.WATCHES) == 68
    assert found["missing"] == [] and found["extra"] == [] and found["tiers"] == TIER_COUNTS
    assert plates.load()["version"] == "plates.2026-12-02.4"


def test_the_twelve_new_cde_watches_read_the_year_entries_and_the_two_lists():
    by_id = {watch["id"]: watch for watch in catalog.WATCHES}
    base = "https://www.cde.org.cn/main/xxgk/listpage/9f9c74c73e0f8f56a8bfbc646055026d"
    for year in range(2016, 2026):
        watch = by_id[f"cde-xxgk-1-{year}"]
        assert watch["request"]["query"] == f"{base}#{year}" and watch["cadence_seconds"] == 7 * 86400
    assert by_id["cde-work"]["request"]["query"].endswith("3cc45b396497b598341ce3af000490e5")
    assert by_id["cde-other"]["request"]["query"].endswith("28a50ba4229862e29ebdf9765b5412ad")
    assert by_id["cde-work"]["cadence_seconds"] == by_id["cde-other"]["cadence_seconds"] == 86400


def test_every_plate_has_a_valid_shape_and_off_ones_carry_no_numbers():
    for item in plates.load()["plates"]:
        assert set(item) - {"open"} == {"watch_id", "tier", "plate", "since", "total_from", "tolerance"}
        assert item["tier"] in plates.TIERS and item["plate"]
        if item["tier"] == "off":
            assert item["since"] is item["total_from"] is item["tolerance"] is None
        else:
            assert item["total_from"] in plates.TOTAL_FROM and item["tolerance"] is not None
    by_id = plates.by_watch()
    assert by_id["cde-xxgk-1"]["since"] == "current_year" and by_id["cde-xxgk-1-2016"]["since"] == "2016-01-01"
    assert by_id["fda-crl"]["total_from"] == "site" and by_id["ct-drug-trials"]["tolerance"] == 0.005
    assert by_id["nmpa-ggtg"]["total_from"] == "pages" and by_id["cde-zdyz"]["tolerance"] == 5


def test_lint_reports_missing_and_extra_and_the_command_exits_1(monkeypatch, capsys):
    real, file = plates.load, plates.load()
    shorter = {**file, "plates": [item for item in file["plates"] if item["watch_id"] != "cde-work"]
               + [{**file["plates"][0], "watch_id": "no-such-watch"}]}
    monkeypatch.setattr(plates, "load", lambda: shorter)
    found = plates.lint()
    assert found["missing"] == ["cde-work"] and found["extra"] == ["no-such-watch"]
    assert coverage_cli.main(["--lint"]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["missing"] == ["cde-work"]
    monkeypatch.setattr(plates, "load", real)
    assert coverage_cli.main(["--lint"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["tiers"] == TIER_COUNTS


# ——verdict 和 gap——


def test_verdict_goes_off_failed_not_read_unknown_ok_short_in_that_order():
    assert row(plate={"tier": "off"}, state={"state": "failed"}, stored=0)["verdict"] == "off"
    assert row(state={"state": "failed"}, stored=0)["verdict"] == "failed"
    assert row(state={"state": "blocked"})["verdict"] == "failed"
    nothing = coverage.build_row("w", {"tier": "must", "total_from": "site", "tolerance": 0}, None, 0, None)
    assert nothing["verdict"] == "not_read" and nothing["state"] is None
    assert row(state={"source_total": None})["verdict"] == "unknown"
    assert row()["verdict"] == "ok"
    assert row(stored=97)["verdict"] == "short"  # gap 3, tolerance 0
    assert row(state={"bottom_reached_at": None})["verdict"] == "short"  # never read to the end: not ok even at gap 0
    assert row(stored=0, state={"state": "idle"})["verdict"] == "short"  # has a state: not "not_read"


def test_tolerance_an_integer_counts_rows_and_a_decimal_is_a_share_of_the_site_total():
    assert row(plate={"tolerance": 5}, stored=95)["verdict"] == "ok"
    assert row(plate={"tolerance": 5}, stored=94)["verdict"] == "short"
    assert row(plate={"tolerance": 0.01}, stored=99)["verdict"] == "ok"  # 1% of 100 is 1
    assert row(plate={"tolerance": 0.01}, stored=98)["verdict"] == "short"
    assert row(plate={"tolerance": 0}, stored=101)["verdict"] == "short"  # more stored than the site says: |gap| counts


def test_gap_is_site_total_less_stored_dups_and_skipped_but_not_unread():
    one = row(stored=90, tally={"dup_rows": 2, "skipped": 3, "unread": 4})
    assert (one["gap"], one["dup_rows"], one["skipped"], one["unread"]) == (5, 2, 3, 4)  # 100 - 90 - 2 - 3
    assert row(stored=90)["gap"] == 10 and row(stored=90)["skipped"] is None  # no finished cycle: nothing taken off
    assert row(state={"source_total": None}, stored=90)["gap"] is None


def test_site_total_comes_from_the_state_for_site_and_from_the_official_count_for_api():
    api_plate = {"total_from": "api", "tolerance": 0.005}
    assert row(plate=api_plate, stored=1000)["site_total"] is None  # the state's own total is a window count: not used
    assert row(plate=api_plate, stored=1000)["verdict"] == "unknown"
    found = row(plate=api_plate, stored=1000, official=1004)
    assert (found["site_total"], found["gap"], found["verdict"]) == (1004, 4, "ok")  # 0.5% of 1004 is 5
    assert row(plate={"total_from": "none"})["site_total"] is None


# ——pages：读到底时对一次账——


def pages_watch():
    return next(SourceWatch.model_validate(w) for w in catalog.WATCHES if w["id"] == "nmpa-zhqyi")


class FakeEngine:
    @contextmanager
    def begin(self):
        yield None


@pytest.fixture
def cycle_db(monkeypatch):
    calls = []
    monkeypatch.setattr(source_refresh.records, "fabric_engine", lambda: FakeEngine())

    def tally(conn, source, query, until):
        calls.append((source, query, until))
        return {"segments": 3, "rows_listed": 640, "skipped": 7, "unread": 1, "dup_rows": 0}

    monkeypatch.setattr(reconcile, "cycle_tally", tally)
    monkeypatch.setattr(reconcile, "stored_counts", lambda conn, watches: {watches[0][0]: 630})
    return calls


def cycle_state():
    return {"request": {"known_stop": 0, "continuation": None}, "segments": 0}


def test_a_pages_entry_records_reconciled_once_at_the_end_of_the_cycle_that_read_to_the_bottom(cycle_db):
    state = cycle_state()
    _segment_done(pages_watch(), state, {"next_continuation": {"cursor": "2"}}, NOW)  # a middle segment
    assert "reconciled" not in state and cycle_db == []
    _segment_done(pages_watch(), state, {"upstream_pagination_exhausted": True, "stop_reason": "upstream_exhausted"}, NOW)
    assert state["reconciled"] == {"at": NOW.isoformat(), "rows_listed": 640, "stored": 630, "skipped": 7, "unread": 1,
                                   "dup_rows": 0, "reread_rows": 0, "attachment_timeouts": 0, "pager_overlaps": 0}
    assert cycle_db == [("nmpa", ENTRY, NOW)]
    kept = dict(state["reconciled"])
    later = cycle_state()
    later["reconciled"] = kept
    _segment_done(pages_watch(), later, {"stop_reason": "reached_known"}, NOW)  # an incremental cycle: stopped at stored
    assert later["reconciled"] == kept and len(cycle_db) == 1


def test_only_a_pages_entry_is_reconciled(cycle_db):
    site = next(SourceWatch.model_validate(w) for w in catalog.WATCHES if w["id"] == "cde-ftjpz")
    state = cycle_state()
    _segment_done(site, state, {"upstream_pagination_exhausted": True, "source_total": 146}, NOW)
    assert "reconciled" not in state and cycle_db == []


def test_the_table_takes_site_total_stored_and_gap_from_reconciled_for_a_pages_entry():
    reconciled = {"rows_listed": 640, "stored": 630, "skipped": 7, "unread": 1, "dup_rows": 0}
    plate = {"tier": "must", "total_from": "pages", "tolerance": 0.01}
    state = {"state": "idle", "bottom_reached_at": "2026-11-26T00:00:00+00:00", "reconciled": reconciled}
    found = coverage.build_row("nmpa-zhqyi", plate, state, 655, {"skipped": 99})  # 655 now: new rows since, not counted
    assert (found["site_total"], found["stored"], found["skipped"], found["unread"], found["gap"]) == (640, 630, 7, 1, 3)
    assert found["verdict"] == "ok"  # 3 <= 1% of 640
    unread = coverage.build_row("nmpa-zhqyi", plate, {"state": "idle"}, 655, None)  # never reconciled
    assert unread["site_total"] is None and unread["verdict"] == "unknown"


# ——库里的数——


class CannedConn:
    """stored_counts 的桩库：按 SQL 里查的是来源还是入口给现成的行，并留下 SQL 和参数。"""

    def __init__(self):
        self.seen = []

    def execute(self, statement, params):
        sql = str(statement)
        self.seen.append((sql, params))
        if "COALESCE(payload->>'entry'" in sql and "GROUP BY 1, 2" in sql:
            return [("cde", "https://x/news", 5), ("cde", "https://x/policy", 7)]
        return SimpleNamespace(all=lambda: [("cde_ftjpz", 146)])


def test_stored_counts_count_by_source_for_a_sole_watch_and_by_entry_otherwise_without_attachments():
    conn = CannedConn()
    found = reconcile.stored_counts(conn, [("cde-ftjpz", "cde_ftjpz", "https://x/ftjpz"),
                                           ("cde-news", "cde", "https://x/news"),
                                           ("cde-policy", "cde", "https://x/policy"),
                                           ("cde-work", "cde", "https://x/work")])
    assert found == {"cde-ftjpz": 146, "cde-news": 5, "cde-policy": 7, "cde-work": 0}
    by_source, by_entry = conn.seen
    assert by_source[1] == {"s": ["cde_ftjpz"]} and by_entry[1]["s"] == ["cde"]
    for sql, _ in conn.seen:  # attachments (source_record_id has #attachment) and replaced versions never count
        assert "position('#attachment' in source_record_id) = 0" in sql and "replaced_by IS NULL" in sql
    assert "COALESCE(payload->>'entry', payload->>'source_url')" in by_entry[0]
    assert reconcile.sole_sources() >= {"cde_ftjpz", "cde_zdyz", "clinicaltrials", "fda_crl"}
    assert not reconcile.sole_sources() & {"cde", "cde_xxgk", "cde_gs", "nmpa"}


# ——对账表和接口——


@pytest.fixture
def fake_table(monkeypatch):
    from fetch import group_counts

    monkeypatch.setattr(group_counts, "receipts", lambda *a: ({}, {}))  # 分组来源（港交所）按公司的数：这些测试里没有
    monkeypatch.setattr(group_counts, "stored_by_group", lambda *a: {})
    monkeypatch.setattr(coverage.records, "fabric_engine", lambda: FakeEngine())
    monkeypatch.setattr(coverage, "_states", lambda conn, watches: {
        "cde-ftjpz": {"state": "idle", "source_total": 146, "bottom_reached_at": "2026-11-25T14:46:53+00:00",
                      "last_success_at": "2026-11-25T14:46:53+00:00"}})
    monkeypatch.setattr(reconcile, "stored_counts", lambda conn, watches: {w[0]: 146 if w[0] == "cde-ftjpz" else 0
                                                                          for w in watches})
    monkeypatch.setattr(reconcile, "cycle_tally", lambda conn, source, query, until: {
        "skipped": 0, "unread": 0, "dup_rows": 0})
    asked = []
    monkeypatch.setattr(coverage, "official_total", lambda watch: asked.append(watch.id) or 1)
    return asked


def test_the_table_has_one_row_per_watch_and_a_last_summary_and_asks_nobody_without_official(fake_table):
    rows, total = coverage.table()
    assert [r["watch_id"] for r in rows] == [w["id"] for w in catalog.WATCHES]
    assert list(rows[0]) == ["watch_id", "tier", "state", "site_total", "stored", "dup_rows", "skipped", "unread", "gap",
                             "reread_rows", "attachment_timeouts", "pager_overlaps", "dead_links", "bottom_reached_at", "last_success_at", "verdict"]
    by_id = {r["watch_id"]: r for r in rows}
    assert by_id["cde-ftjpz"]["verdict"] == "ok" and by_id["cde-xxgk-1-2016"]["verdict"] == "not_read"
    assert by_id["who-recent"]["verdict"] == "off"
    assert total == {"plates": "plates.2026-12-02.4", "watches": 68, "must_ok": 1, "must_total": 32,
                     "by_verdict": {"off": 3, "failed": 0, "not_read": 64, "unknown": 0, "ok": 1, "short": 0}}
    assert fake_table == []  # no official count asked for


def test_official_asks_only_the_api_entries_once_each(fake_table):
    rows, _ = coverage.table(official=True)
    assert sorted(fake_table) == sorted(i["watch_id"] for i in plates.load()["plates"] if i["total_from"] == "api")
    # fda-crl 站上报总数，不再现调官方；M48 起 SEC 两个入口也按名单现数（每家一个请求）
    assert sorted(fake_table) == ["ct-drug-trials", "fda-enforcement", "sec-8k", "sec-filings"]


def test_the_command_prints_one_json_per_line_rows_then_the_summary(fake_table, capsys):
    assert coverage_cli.main([]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(lines) == 69 and "watch_id" in lines[0] and lines[-1]["watches"] == 68 and "verdict" not in lines[-1]


def test_the_coverage_route_returns_the_same_table_with_the_read_token(fake_table, monkeypatch):
    monkeypatch.setenv("DATAFABRIC_READ_TOKEN", "mock-reader")
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.get("/api/fabric/collection/coverage").status_code == 401
    body = client.get("/api/fabric/collection/coverage", headers={"Authorization": "Bearer mock-reader"}).json()
    rows, total = coverage.table()
    assert body["rows"] == rows and {k: v for k, v in body.items() if k != "rows"} == total
    assert fake_table == []  # the route never asks for the official count


# ——档位管开关——


def test_the_scheduler_reads_only_the_tiers_in_datafabric_tiers_default_must(monkeypatch):
    monkeypatch.delenv("DATAFABRIC_WATCHES", raising=False)
    monkeypatch.delenv("DATAFABRIC_TIERS", raising=False)
    must = {watch.id for watch in scheduled_watches()}
    assert len(must) == 32 and {plates.tier_of(name) for name in must} == {"must"}
    assert {"cde-work", "cde-xxgk-1-2016", "fda-crl"} <= must and not {"hkex", "who-recent", "biorxiv"} & must
    monkeypatch.setenv("DATAFABRIC_TIERS", "must, should")
    assert len(scheduled_watches()) == 38
    monkeypatch.setenv("DATAFABRIC_TIERS", "off")
    assert scheduled_watches() == []  # off 档任何时候都不读
    monkeypatch.setenv("DATAFABRIC_TIERS", "must,sometimes")
    with pytest.raises(FabricError) as bad:
        scheduled_watches()
    assert bad.value.code == "source_watch_configuration"


def test_an_explicit_datafabric_watches_is_not_filtered_by_tier(monkeypatch):
    chosen = [w for w in catalog.WATCHES if w["id"] in ("biorxiv", "who-recent")]
    monkeypatch.setenv("DATAFABRIC_WATCHES", json.dumps(chosen))
    monkeypatch.delenv("DATAFABRIC_TIERS", raising=False)
    assert {watch.id for watch in scheduled_watches()} == {"biorxiv", "who-recent"}
    assert {watch.id for watch in source_refresh.watches()} == {"biorxiv", "who-recent"}
    assert len(source_refresh.catalog_watches()) == 68  # the table does not follow the env


def test_refresh_once_walks_the_scheduled_watches(monkeypatch):
    monkeypatch.setattr(source_refresh, "scheduled_watches", lambda: [])
    assert source_refresh.refresh_once() == []


# ——recollect 拒绝 off 档——


def test_recollect_refuses_an_off_tier_watch_before_touching_the_database(monkeypatch, capsys):
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://nobody@127.0.0.1/fabric_check")
    monkeypatch.setattr(recollect, "drive", lambda *a: pytest.fail("must not reach the database"))
    assert recollect.main(["cde-ftjpz", "who-recent", "gdelt-fda-approval"]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "error": "off_tier_watch", "watch_ids": ["who-recent", "gdelt-fda-approval"]}


# ——source-health 不再带按来源对账的三项——


def test_source_health_no_longer_carries_the_per_source_totals(monkeypatch):
    watch = next(w for w in catalog.WATCHES if w["id"] == "who-recent")
    monkeypatch.setenv("DATAFABRIC_WATCHES", json.dumps([watch]))
    key = _key(source_refresh.watches()[0])

    class Conn:
        def execute(self, *args, **kwargs):
            return SimpleNamespace(all=lambda: [(key, {"state": "idle", "source_total": 12})])

    class Engine:
        @contextmanager
        def begin(self):
            yield Conn()

    monkeypatch.setattr(source_refresh.records, "fabric_engine", lambda: Engine())
    monkeypatch.setattr(source_refresh.records, "_source", lambda conn, source_id: None)
    health = source_refresh.source_health("who_don")
    assert set(health["collection"]) == {"state", "last_recorded_success_at", "last_recorded_failure_at", "scope",
                                         "coverage"}
    source = open(source_refresh.__file__, encoding="utf-8").read()
    assert not any(name in source for name in ("missing_from_store", "stored_current"))


def _with_open(monkeypatch, names, tier_of=None):
    """把清单里 names 这几项写上 "open": true（不改文件，只换 plates.load 读到的内容）。"""
    data = plates.load()
    for item in data["plates"]:
        if item["watch_id"] in names:
            item["open"] = True
    monkeypatch.setattr(plates, "load", lambda: data)


def test_open_turns_on_one_watch_without_its_tier(monkeypatch):
    """清单里单独写了 "open": true 的入口，不看档位也被调度；别的同档入口不受影响。"""
    monkeypatch.delenv("DATAFABRIC_WATCHES", raising=False)
    monkeypatch.delenv("DATAFABRIC_TIERS", raising=False)
    assert plates.lint()["open"] == [] and plates.lint()["scheduled"] == 32
    _with_open(monkeypatch, {"hkex"})
    ids = {watch.id for watch in scheduled_watches()}
    assert "hkex" in ids and "hkex-reports" not in ids and len(ids) == 33
    found = plates.lint()
    assert found["open"] == ["hkex"] and found["scheduled"] == 33


def test_open_is_ignored_on_an_off_tier_watch(monkeypatch):
    """off 档即使写了 open 也不读，lint 的 open 名单里也不列。"""
    monkeypatch.delenv("DATAFABRIC_WATCHES", raising=False)
    monkeypatch.delenv("DATAFABRIC_TIERS", raising=False)
    _with_open(monkeypatch, {"who-recent", "hkex"})
    assert "who-recent" not in {watch.id for watch in scheduled_watches()}
    found = plates.lint()
    assert found["open"] == ["hkex"] and found["scheduled"] == 33
    monkeypatch.setenv("DATAFABRIC_TIERS", "must,off")
    assert "who-recent" not in {watch.id for watch in scheduled_watches()}


def test_the_plates_totals_after_the_ruling():
    """裁定后：fda-crl 站上报总数（site）；sec-8k、sec-filings 原先没有总数（none），M48 按公司现数做好以后改回 api。"""
    items = plates.by_watch()
    assert items["fda-crl"]["total_from"] == "site"
    assert items["sec-8k"]["total_from"] == items["sec-filings"]["total_from"] == "api"


# ——三个只看不算的数和翻页漏条目的判定例外（M39-R11，coverage_extra）——


def test_coverage_extra_the_row_has_reread_rows_attachment_timeouts_and_pager_overlaps_and_they_do_not_move_gap():
    tally = {"dup_rows": 0, "skipped": 6, "unread": 0, "reread_rows": 3, "attachment_timeouts": 2, "pager_overlaps": 0}
    found = row(state={"source_total": 117}, stored=111, tally=tally)
    assert (found["reread_rows"], found["attachment_timeouts"], found["pager_overlaps"]) == (3, 2, 0)
    assert found["gap"] == 0 and found["verdict"] == "ok"  # 三个数都不进 gap、不改判定
    missing = row(state={"source_total": 117}, stored=111, tally={"skipped": 6, "unread": 0})  # 回执里没有这些键的段按 0 算
    assert (missing["reread_rows"], missing["attachment_timeouts"], missing["pager_overlaps"]) == (0, 0, 0)
    never = row(state={"source_total": 117, "bottom_reached_at": None}, stored=111)  # 还没有读到底的周期（没有汇总）：三个数是空的
    assert never["reread_rows"] is never["attachment_timeouts"] is never["pager_overlaps"] is None


def test_coverage_extra_an_overlap_with_the_count_one_short_is_short_even_inside_the_tolerance_and_a_balanced_one_is_not():
    plate = {"tier": "must", "total_from": "site", "tolerance": 2}
    state = {"state": "idle", "source_total": 117, "bottom_reached_at": "2026-11-27T05:00:00+00:00"}
    short = coverage.build_row("cde-policy", plate, state, 110, {"skipped": 6, "unread": 0, "pager_overlaps": 1})
    assert short["gap"] == 1 and short["verdict"] == "short"  # 差 1 条，容差 2 也不许抵：翻页漏掉的是补得回来的
    quiet = coverage.build_row("cde-policy", plate, state, 110, {"skipped": 6, "unread": 0, "pager_overlaps": 0})
    assert quiet["verdict"] == "ok"  # 没有跨页再出现：差 1 条仍在容差里
    balanced = coverage.build_row("cde-policy", plate, state, 111, {"skipped": 6, "unread": 0, "pager_overlaps": 5})
    assert balanced["verdict"] == "ok"  # 等式成立的，跨页再出现再多也照常判
    dead_link = coverage.build_row("cde-policy", plate, state, 110, {"skipped": 6, "unread": 1, "pager_overlaps": 3})
    assert dead_link["verdict"] == "ok"  # 存了的加跳过的加读不到的等于站上总数：读不到的算着落，照常判


# ——已核实的死链：对账时从没读到挪到跳过——


def test_with_dead_links_counts_what_the_cycle_still_lists_as_unread(monkeypatch):
    watch = next(w for w in source_refresh.catalog_watches() if w.id == "cde-work")
    asked = []
    monkeypatch.setattr(reconcile, "cycle_dead", lambda conn, source, query, until, dead: asked.append(dead) or 4)
    tally = {"dup_rows": 0, "skipped": 4, "unread": 7}
    assert row(plate={"tolerance": 5}, state={"source_total": 3808}, stored=3797, tally=tally)["verdict"] == "short"  # gap 7
    moved = coverage.with_dead_links(None, watch, NOW, tally)
    assert (moved["skipped"], moved["unread"], moved["dead_links"]) == (8, 3, 4) and len(asked[0]) == 4
    one = row(plate={"tolerance": 5}, state={"source_total": 3808}, stored=3797, tally=moved)
    assert (one["gap"], one["skipped"], one["unread"], one["dead_links"], one["verdict"]) == (3, 8, 3, 4, "ok")
    monkeypatch.setattr(reconcile, "cycle_dead", lambda *a: 0)  # read since: no longer in unread_items, nothing moves
    assert coverage.with_dead_links(None, watch, NOW, tally) == {**tally, "dead_links": 0}
    other = next(w for w in source_refresh.catalog_watches() if w.id == "cde-zdyz")
    assert coverage.with_dead_links(None, other, NOW, tally) is tally and coverage.with_dead_links(None, watch, NOW, None) is None


def test_the_dead_links_file_is_well_formed():
    items = deadlinks.load()["items"]
    assert len({i["url"] for i in items}) == len(items) and {i["watch_id"] for i in items} <= set(plates.by_watch())
    assert deadlinks.count("cde-work") == 4 and deadlinks.count("cde-zdyz") == 0
