"""M44：每天定时。调度认禁读标记、被站点拒绝的入口停住、每天一行对账快照、跨年缺年份。不连库、不出网：库换成桩。"""

import json
import re
import sys
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from fetch import catalog, coverage_daily, plates, source_refresh
from ops import coverage as coverage_cli
from ops import recollect, wipe
from run import scheduler
from store.record_models import FabricError

ROOT = Path(__file__).resolve().parents[1]
BJ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 2, 6, 0, tzinfo=BJ)


# ——跨年缺年份（M44-R6）——


def test_missing_years_reports_2026_on_2027_01_02(monkeypatch, capsys):
    monkeypatch.setattr(plates, "today", lambda: date(2027, 1, 2))
    assert plates.missing_years() == [2026]
    assert plates.lint()["missing_years"] == [2026]
    assert coverage_cli.main(["--lint"]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["missing_years"] == [2026]


def test_missing_years_is_empty_in_2026_and_lint_passes(monkeypatch, capsys):
    monkeypatch.setattr(plates, "today", lambda: date(2026, 12, 2))
    assert plates.missing_years() == []
    assert coverage_cli.main(["--lint"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["scheduled"] == 32


def test_missing_years_also_notices_a_year_missing_from_the_plates_file(monkeypatch):
    monkeypatch.setattr(plates, "today", lambda: date(2026, 12, 2))
    kept = [i for i in plates.load()["plates"] if i["watch_id"] != "cde-xxgk-1-2020"]
    monkeypatch.setattr(plates, "load", lambda: {"version": "x", "plates": kept})
    assert plates.missing_years() == [2020]


def test_since_current_year_is_resolved_on_use():
    item = plates.by_watch()["cde-xxgk-1"]
    assert item["since"] == "current_year"
    assert plates.since_of(item, date(2027, 5, 1)) == "2027-01-01"
    assert plates.since_of(plates.by_watch()["cde-xxgk-1-2016"]) == "2016-01-01"
    assert plates.since_of(plates.by_watch()["ct-drug-trials"]) is None


# ——站点拒绝：入口停住——


def run_of(*, http=None, code=None, message=None):
    error = {"code": code, "message": message} if (code or message) else None
    return SimpleNamespace(coverage={"http_status": http or {}}, error=error)


@pytest.mark.parametrize("run", [
    run_of(http={"412": 1}), run_of(http={"403": 2, "200": 5}), run_of(code="site_refused"),
    run_of(code="source_read_failed", message="公开来源读取失败（HTTP 412）"),
    run_of(code="source_read_failed", message="回的不是 JSON，疑似验证页"),
])
def test_a_site_refusal_is_recognised(run):
    assert source_refresh.site_refused(run)


@pytest.mark.parametrize("run", [
    run_of(http={"429": 3}), run_of(http={"503": 1, "error": 2}), run_of(http={"200": 4, "404": 1}),
    run_of(code="source_read_failed", message="公开来源读取失败（HTTP 500）"), run_of(),
])
def test_other_failures_are_not_a_refusal(run):
    assert not source_refresh.site_refused(run)


def a_watch():
    return source_refresh.SourceWatch.model_validate(next(w for w in catalog.WATCHES if w["id"] == "cde-gs-tp"))


def test_a_refused_watch_is_stopped_blocked_with_no_next_check():
    state = {"state": "running", "active_run_id": "r1", "request": {"x": 1}, "next_check_at": "2026-12-02T00:00:00+00:00"}
    exc = FabricError(source_refresh.SITE_REFUSED, "站点拒绝", 403)
    source_refresh._failed(a_watch(), state, exc, datetime(2026, 12, 2, tzinfo=BJ), "source_read_failed：HTTP 412")
    assert state["state"] == "blocked" and state["site_refused"] is True
    assert "next_check_at" not in state and "active_run_id" not in state and state["request"] == {"x": 1}
    assert state["error"]["code"] == source_refresh.SITE_REFUSED and "HTTP 412" in state["error"]["detail"]


def test_an_ordinary_failure_still_retries_tomorrow():
    state = {"state": "running", "request": {"x": 1}}
    exc = FabricError("source_watch_failed", "这一段读取失败", 503)
    source_refresh._failed(a_watch(), state, exc, datetime(2026, 12, 2, tzinfo=BJ))
    assert state["state"] == "failed" and state.get("site_refused") is None and state["next_check_at"]


class FakeConn:
    def __init__(self, state):
        self.state, self.sql = state, []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.sql.append(sql)
        if "FROM fabric_sources" in sql:
            return SimpleNamespace(scalars=lambda: ["cde_gs"])
        if "clock_timestamp() AS now" in sql:
            return SimpleNamespace(first=lambda: SimpleNamespace(state=self.state, now=datetime(2026, 12, 2, tzinfo=BJ)))
        return SimpleNamespace()


class FakeEngine:
    def __init__(self, state):
        self.conn = FakeConn(state)

    def begin(self):
        return nullcontext(self.conn)


def test_the_scheduler_never_steps_a_refused_watch(monkeypatch):
    watch = next(w for w in catalog.WATCHES if w["id"] == "cde-gs-tp")
    monkeypatch.setenv("DATAFABRIC_WATCHES", json.dumps([watch]))
    engine = FakeEngine({"state": "blocked", "site_refused": True})
    monkeypatch.setattr(source_refresh.records, "fabric_engine", lambda: engine)
    monkeypatch.setattr(source_refresh, "_step", lambda *a: pytest.fail("a refused watch must not be stepped"))
    assert source_refresh.refresh_once() == [{"watch_id": "cde-gs-tp", "state": "blocked"}]


def test_a_manual_recollect_releases_a_refused_watch(monkeypatch):
    engine = FakeEngine({})
    monkeypatch.setattr("store.records.fabric_engine", lambda: engine)
    recollect.make_due("k")
    assert "- 'site_refused'" in engine.conn.sql[0] and "- 'next_check_at'" in engine.conn.sql[0]


# ——调度认禁读标记——


def test_the_scheduler_idles_a_round_when_the_quiet_hold_file_is_there(monkeypatch, tmp_path, capsys):
    hold = tmp_path / "hold"
    hold.write_text("")
    monkeypatch.setattr(recollect, "QUIET_HOLD", hold)
    monkeypatch.setattr(scheduler, "refresh_once", lambda: pytest.fail("no work while the hold file is there"))
    monkeypatch.setattr(sys, "argv", ["scheduler", "--once"])
    scheduler.main()
    assert json.loads(capsys.readouterr().out) == {"state": "quiet_hold"}


def test_the_scheduler_works_again_when_the_hold_file_is_gone(monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "refresh_once", lambda: [{"watch_id": "a", "state": "idle"}])
    monkeypatch.setattr(sys, "argv", ["scheduler", "--once"])
    scheduler.main()
    assert "source_refresh" in capsys.readouterr().out


# ——每天一行对账快照——


def clock(*moments):
    it = iter(moments)
    last = [moments[-1]]

    def now():
        last[0] = next(it, last[0])
        return last[0]

    return now


def test_the_snapshot_waits_for_readers_and_goes_ahead_once_they_are_done():
    reads, slept = iter([["a"], ["a"], []]), []
    now = clock(NOW, NOW, NOW.replace(minute=1), NOW.replace(minute=2), NOW.replace(minute=2))
    waited, still = coverage_daily.wait_for_readers(now=now, sleep=slept.append, reading=lambda: next(reads))
    assert still == [] and len(slept) == 2 and waited == 120


def test_the_snapshot_stops_waiting_at_0700_and_names_who_was_still_reading():
    seven = NOW.replace(hour=7)
    now = clock(NOW, NOW, seven, seven)
    waited, still = coverage_daily.wait_for_readers(now=now, sleep=lambda s: None, reading=lambda: ["cde-gs-tp"])
    assert still == ["cde-gs-tp"]


def test_after_0700_the_snapshot_does_not_wait_at_all():
    late = NOW.replace(hour=7, minute=20)
    waited, still = coverage_daily.wait_for_readers(now=lambda: late, sleep=lambda s: pytest.fail("no waiting"), reading=lambda: ["x"])
    assert still == ["x"] and waited == 0


def test_the_snapshot_writes_one_day_in_one_transaction_and_marks_the_readers():
    engine = FakeEngine({})
    rows = [{"watch_id": "a", "tier": "must", "state": "idle", "site_total": 3, "stored": 3, "gap": 0, "verdict": "ok", "last_success_at": None},
            {"watch_id": "b", "tier": "must", "state": "running", "site_total": None, "stored": 1, "gap": None, "verdict": "unknown", "last_success_at": None}]
    seen = []
    engine.conn.execute = lambda s, p=None: seen.append((str(s), p))
    coverage_daily.write(engine, date(2026, 12, 2), rows, ["b"], NOW)
    assert seen[0][0].startswith("DELETE FROM fabric_coverage_daily") and seen[0][1] == {"day": date(2026, 12, 2)}
    assert [p["watch_id"] for _, p in seen[1:]] == ["a", "b"] and [p["reading"] for _, p in seen[1:]] == [False, True]


def snapshot_with(monkeypatch, lint, readers=()):
    monkeypatch.setattr(plates, "lint", lambda: lint)
    monkeypatch.setattr(coverage_daily.coverage, "table", lambda official: ([], {"must_ok": 32, "must_total": 32, "by_verdict": {}}))
    written = []
    monkeypatch.setattr(coverage_daily, "write", lambda *a: written.append(a))
    monkeypatch.setattr(coverage_daily.records, "fabric_engine", lambda: None)
    out = coverage_daily.snapshot(True, now=lambda: NOW, sleep=lambda s: None, reading=lambda: list(readers))
    return out, written


GOOD = {"watches": 61, "in_plates": 61, "missing": [], "extra": [], "missing_years": []}


def test_a_failed_lint_still_writes_and_says_so(monkeypatch):
    out, written = snapshot_with(monkeypatch, {**GOOD, "missing_years": [2026]})
    assert out["lint_failed"] is True and out["missing_years"] == [2026] and len(written) == 1 and out["day"] == "2026-12-02"


def test_a_clean_lint_and_no_readers(monkeypatch):
    out, written = snapshot_with(monkeypatch, GOOD)
    assert out["lint_failed"] is False and out["reading_during_snapshot"] == [] and out["must_ok"] == 32 and written[0][3] == []


def test_snapshot_needs_an_explicit_fabric_db(monkeypatch, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert coverage_cli.main(["--snapshot"]) == 2
    assert "FABRIC_DB_required" in capsys.readouterr().out


# ——迁移、清库、单元文件——


def test_v062_only_adds_the_daily_coverage_table():
    sql = (ROOT / "store/migrations/versions/V062__coverage_daily.sql").read_text(encoding="utf-8")
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert re.findall(r"(?i)\b(create|alter|drop|insert|update|delete|truncate)\b", code) == ["CREATE"]
    assert "fabric_coverage_daily" in code and "PRIMARY KEY (day, watch_id)" in code


def test_the_wipe_clears_the_daily_coverage_table_too():
    rows = [("fabric_versions",), ("fabric_coverage_daily",), ("fabric_sources",), ("fabric_schema_ledger_events",)]
    conn = SimpleNamespace(execute=lambda s: iter(rows))
    assert wipe.wipe_tables(conn) == ["fabric_versions", "fabric_coverage_daily"] and "fabric_coverage_daily" not in wipe.KEEP


def test_the_new_timer_is_0605_beijing_and_the_inventory_one_0610():
    coverage_timer = (ROOT / "ops/systemd/datafabric-coverage.timer").read_text(encoding="utf-8")
    inventory_timer = (ROOT / "ops/systemd/datafabric-inventory.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 06:05:00 Asia/Shanghai" in coverage_timer
    assert "OnCalendar=*-*-* 06:10:00 Asia/Shanghai" in inventory_timer
    service = (ROOT / "ops/systemd/datafabric-coverage.service").read_text(encoding="utf-8")
    assert "ops/coverage.py --snapshot --official" in service and "FABRIC_DB=fabric" in service
