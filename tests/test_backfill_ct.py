"""M41-R1、R2、R3：ClinicalTrials 全量回填。ops/recollect.py ct-drug-trials --backfill：不带更新日期窗口、用计划自己的查询式一段接一段读到底，
读到底记 bottom_reached_at、把 window_checkpoint 设成回填开始那天减 2 天、回到 idle，读不到的登记写进清单文件。
不连库、不出网：运行、计划状态、对账的库查询都换成替身；"读到底"用 3 段的小盘子走一遍。"""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fetch import catalog, source_refresh
from fetch.source_refresh import SourceWatch, _cycle_done, _failed, _step, backfill_checkpoint, begin_backfill
from ops import recollect
from store.record_models import FabricError

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
STARTED = "2026-11-27T09:30:00+00:00"
WATCH = next(w for w in catalog.WATCHES if w["id"] == "ct-drug-trials")
PLAN = SourceWatch.model_validate(WATCH)


def done(coverage):
    return SimpleNamespace(id="r", attempt=1, state="completed", created_at=NOW, error=None, coverage=coverage)


def serve(monkeypatch, runs):
    """每建一个任务就给下一个读完的运行；返回建过的请求。"""
    made = []

    def create_fetch(request):
        made.append(request)
        return runs[len(made) - 1], True

    monkeypatch.setattr(source_refresh.records, "create_fetch", create_fetch)
    monkeypatch.setattr(source_refresh.records, "read_run", lambda run_id: runs[len(made) - 1])
    monkeypatch.setattr(source_refresh.records, "disk_status", lambda: {"low": False})
    return made


def test_backfill_cycle_reads_the_plans_own_query_without_a_window_and_a_normal_cycle_still_has_one(monkeypatch):
    made = serve(monkeypatch, [done({"next_continuation": {"cursor": "c1", "read_count": 100}, "source_total": 250}),
                               done({"next_continuation": {"cursor": "c2", "read_count": 200}, "source_total": 250})])
    state = {"backfill": True, "backfill_started_at": STARTED}
    _step(PLAN, state, NOW)
    assert made[0].query == WATCH["request"]["query"] and "LastUpdatePostDate" not in made[0].query
    assert made[0].known_stop == 0 and made[0].continuation is None
    assert state["window_started_at"] is None and state["window_ended_at"] is None and state["state"] == "running"
    _step(PLAN, state, NOW)  # 第二段接着第一段给的位置读，查询式不变
    assert made[1].continuation.cursor == "c1" and made[1].query == WATCH["request"]["query"]
    assert state["segments"] == 2 and state["source_total"] == 250
    normal = {}
    serve(monkeypatch, [done({"next_continuation": {"cursor": "c", "read_count": 1}})])
    _step(PLAN, normal, NOW)
    assert normal["window_started_at"] is not None and "backfill" not in normal


def test_backfill_reading_to_the_bottom_notes_it_sets_the_checkpoint_two_days_before_the_start_and_goes_idle(monkeypatch):
    """3 段的小盘子：读完最后一段（来源报读到底）以后，计划状态是 idle、有读到底的时间、检查点是回填开始那天减 2 天、没有 backfill 标记。"""
    made = serve(monkeypatch, [done({"next_continuation": {"cursor": "c1", "read_count": 100}}),
                               done({"next_continuation": {"cursor": "c2", "read_count": 200}}),
                               done({"upstream_pagination_exhausted": True, "stop_reason": "upstream_exhausted", "source_total": 250,
                                     "unread_items": [{"url": "NCT00000001", "reason": "原件超过单条 1 MiB 上限，没有存"}]})])
    state = {"backfill": True, "backfill_started_at": STARTED}
    for _ in range(3):
        _step(PLAN, state, NOW)
    assert len(made) == 3 and state["state"] == "idle" and state["segments"] == 3
    assert state["bottom_reached_at"] == NOW.isoformat() and state["window_checkpoint"] == "2026-11-25T00:00:00+00:00"
    assert "backfill" not in state and "request" not in state and state["last_success_at"] == NOW.isoformat()
    from fetch.windows import cycle_request  # 下一个周期就是日更：窗口从检查点减重叠的 2 天起
    request, start, _ = cycle_request(PLAN, state, NOW)
    assert "LastUpdatePostDate]RANGE[2026-11-23," in request["query"] and start.date().isoformat() == "2026-11-23"


def test_backfill_checkpoint_is_the_start_day_in_utc_minus_two_days():
    assert backfill_checkpoint("2026-11-27T23:59:00+00:00") == "2026-11-25T00:00:00+00:00"
    assert backfill_checkpoint("2026-11-28T03:00:00+08:00") == "2026-11-25T00:00:00+00:00"  # 北京时间 11-28 03:00 是 UTC 的 11-27


def test_backfill_a_failed_segment_never_gives_up_the_cycle_so_the_resume_position_stays(monkeypatch):
    error = FabricError("source_watch_failed", "这一段读取失败", 503)
    request = {"continuation": {"cursor": "c9", "read_count": 900}}
    state = {"backfill": True, "request": request, "segments": 9, "fail_streak": 2}
    _failed(PLAN, state, error, NOW)
    assert state["fail_streak"] == 3 and state["request"] == request and state["segments"] == 9 and state["state"] == "failed"
    plain = {"request": request, "segments": 9, "fail_streak": 2}
    _failed(PLAN, plain, error, NOW)  # 平常的周期连续失败 3 次放弃这一周期
    assert "request" not in plain and plain["read_all"] is True


class Conn:
    """begin_backfill 用的库连接替身：第二条（SELECT）给 row，记下最后一条 UPDATE 写的状态。"""

    def __init__(self, state):
        self.state, self.written = state, None

    def execute(self, statement, params=None):
        sql = str(statement)
        if sql.startswith("SELECT"):
            return SimpleNamespace(one=lambda: SimpleNamespace(state=self.state, now=NOW))
        if sql.startswith("UPDATE"):
            self.written = json.loads(params["state"])
        return None


def fake_engine(monkeypatch, state):
    conn = Conn(state)

    @contextmanager
    def begin():
        yield conn

    monkeypatch.setattr(source_refresh.records, "fabric_engine", lambda: SimpleNamespace(begin=begin))
    return conn


def test_begin_backfill_marks_a_new_state_resumes_an_interrupted_one_and_refuses_a_windowed_cycle_in_flight(monkeypatch):
    conn = fake_engine(monkeypatch, {})
    assert begin_backfill(PLAN) is False and conn.written == {"backfill": True, "backfill_started_at": NOW.isoformat()}
    conn = fake_engine(monkeypatch, {"backfill": True, "backfill_started_at": STARTED, "request": {}, "segments": 4})
    assert begin_backfill(PLAN) is True and conn.written is None  # 接着读：什么都不改
    fake_engine(monkeypatch, {"request": {"known_stop": 0}, "segments": 1})
    with pytest.raises(FabricError) as caught:
        begin_backfill(PLAN)
    assert caught.value.code == "backfill_cycle_in_progress"
    conn = fake_engine(monkeypatch, {"state": "idle", "bottom_reached_at": STARTED, "window_checkpoint": STARTED})
    assert begin_backfill(PLAN) is False and conn.written["backfill"] is True  # 读到过底以后再回填一遍也行


def test_unread_list_keeps_the_first_line_of_each_trial_and_a_clean_run_still_writes_an_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr(recollect, "LOG_DIR", tmp_path)
    rows = recollect._first_seen([("NCT01", "a\nb"), ("NCT02", "c"), ("NCT01", "again")])
    assert rows == [("NCT01", "a\nb"), ("NCT02", "c")]
    path = recollect.write_unread("ct-drug-trials", rows)
    assert path.name == f"unread-ct-drug-trials-{datetime.now():%Y%m%d}.txt"
    assert path.read_text(encoding="utf-8").splitlines() == ["NCT01\ta b", "NCT02\tc"]  # 每行一个登记号，原因里的换行压成空格
    assert recollect.write_unread("ct-drug-trials", []).read_text() == ""  # 同一天重跑、没有读不到的：旧清单被盖掉


@pytest.mark.parametrize(("unread", "over"), [(0, False), (1140, False), (1141, True)])
def test_unread_over_half_a_percent_of_the_site_total_is_flagged_for_product(monkeypatch, tmp_path, unread, over):
    monkeypatch.setattr(recollect, "LOG_DIR", tmp_path)
    state = {"cycle_started_at": STARTED, "source_total": 228196, "window_checkpoint": "c", "bottom_reached_at": "b"}
    monkeypatch.setattr(recollect, "read_state", lambda key: state)
    monkeypatch.setattr(recollect, "cycle_unread", lambda source, query, since: [(f"NCT{i:08d}", "r") for i in range(unread)])
    got = recollect.finish_backfill(WATCH)
    assert got["unread"] == unread and got["unread_over_threshold"] is over  # 228196 的 0.5% 是 1140.98
    assert got["window_checkpoint"] == "c" and len(Path(got["unread_file"]).read_text().splitlines()) == unread


def test_backfill_drives_the_plan_and_adds_the_unread_list_only_when_the_cycle_is_over(monkeypatch):
    steps = []
    monkeypatch.setattr(source_refresh, "begin_backfill", lambda plan: steps.append("begin") or False)
    monkeypatch.setattr(recollect, "drive", lambda watch, max_segments, max_steps: steps.append((max_segments, max_steps)) or {"state": result["state"]})
    monkeypatch.setattr(recollect, "finish_backfill", lambda watch: {"unread": 2})
    result = {"state": "stopped"}
    assert recollect.backfill(WATCH, 3) == {"state": "stopped", "backfill": "started"}  # 没读完：不写清单
    result["state"] = "idle"
    assert recollect.backfill(WATCH, 0) == {"state": "idle", "backfill": "started", "unread": 2}
    assert steps == ["begin", (3, recollect.BACKFILL_MAX_STEPS), "begin", (0, recollect.BACKFILL_MAX_STEPS)]  # 一段两步，约 2,300 段：步数上限要放大
    assert recollect.BACKFILL_MAX_STEPS >= 2 * 2300 * 2


def test_backfill_with_a_windowed_cycle_in_flight_reports_the_refusal_and_does_not_drive(monkeypatch):
    def refuse(plan):
        raise FabricError("backfill_cycle_in_progress", "这个计划有普通周期正在读，先让它读完", 409)

    monkeypatch.setattr(source_refresh, "begin_backfill", refuse)
    monkeypatch.setattr(recollect, "drive", lambda *a, **k: pytest.fail("不该读"))
    got = recollect.backfill(WATCH, 0)
    assert got["state"] == "failed" and got["error"].startswith("backfill_cycle_in_progress")


@pytest.fixture
def isolated_db(monkeypatch):
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://u@h/fabric_check")


def test_backfill_is_for_the_clinicaltrials_plan_alone_and_refuses_before_any_request(isolated_db, capsys):
    assert recollect.main(["cde-policy", "--backfill"]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"error": "backfill_unsupported", "watch_id": "cde-policy"}
    assert recollect.main(["ct-drug-trials", "fda-crl", "--backfill"]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"error": "backfill_one_watch_alone"}
    assert recollect.main(["ct-drug-trials", "--backfill", "--fill"]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"error": "backfill_one_watch_alone"}


def test_backfill_still_needs_FABRIC_DB_given_explicitly(monkeypatch, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert recollect.main(["ct-drug-trials", "--backfill"]) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"error": "FABRIC_DB_required"}


def test_cycle_done_for_a_normal_window_cycle_is_unchanged_by_the_backfill_branch():
    state = {"request": {}, "window_ended_at": "2026-11-27T11:00:00+00:00", "segments": 1, "unclean": False}
    _cycle_done(PLAN, state, {"upstream_pagination_exhausted": True}, NOW, had_bottom=True, gap_free=True)
    assert state["window_checkpoint"] == "2026-11-27T11:00:00+00:00" and state["state"] == "idle"
