"""每天一行对账快照（M44-R2）：把按入口对账表（fetch/coverage.py · table()）当时的样子写进 fabric_coverage_daily，历史一天一份。
和家底快照（fetch/inventory.py，整份重写、不留历史）是两回事，两个都每天跑。

ops/coverage.py --snapshot 调这里的 snapshot()：
  1. 先查清单（plates.lint()）：不过不停，最后一行带 "lint_failed": true，当天验收不记"通过"。
  2. 有入口正在读（计划状态 running）：等，最多等到当天北京时间 07:00（每 30 秒看一次）；过了 07:00 还在读，照落，
     那几个入口的 reading_during_snapshot 记 true，最后一行列出它们。已经过了 07:00 才起的：不等。
  3. 现算对账表（带 --official 时对两个官方接口各发一个请求），一个事务里删掉这一天的旧行、写新行；同一天重跑覆盖，不留半份。
day 是北京日。表只加不改，清库（ops/wipe.py）会一起清掉。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import text

from fetch import coverage, plates, source_refresh
from store import records

BEIJING = ZoneInfo("Asia/Shanghai")
DEADLINE_HOUR = 7  # 最多推到北京时间 07:00
POLL_SECONDS = 30


def now_beijing() -> datetime:
    return datetime.now(BEIJING)


def reading_now() -> list[str]:
    """计划状态是 running 的入口（采集在读）。只读。"""
    watches = source_refresh.catalog_watches()
    with records.fabric_engine().begin() as conn:
        states = coverage._states(conn, watches)
    return sorted(watch_id for watch_id, state in states.items() if state.get("state") == "running")


def wait_for_readers(*, now=now_beijing, sleep=time.sleep, reading=reading_now) -> tuple[int, list[str]]:
    """等采集读完，最多等到当天 07:00。返回（等了几秒，到点还在读的入口）。"""
    start = now()
    deadline = start.replace(hour=DEADLINE_HOUR, minute=0, second=0, microsecond=0)
    readers = reading()
    while readers and now() < deadline:
        sleep(min(POLL_SECONDS, max(1.0, (deadline - now()).total_seconds())))
        readers = reading()
    return int((now() - start).total_seconds()), readers


def write(engine, day, rows: list[dict], readers: list[str], at: datetime) -> None:
    """一个事务：删这一天的旧行，写新行。"""
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM fabric_coverage_daily WHERE day = :day"), {"day": day})
        for row in rows:
            conn.execute(text(
                "INSERT INTO fabric_coverage_daily (day, watch_id, tier, state, site_total, stored, gap, verdict, last_success_at, "
                "reading_during_snapshot, snapshot_at) VALUES (:day, :watch_id, :tier, :state, :site_total, :stored, :gap, :verdict, "
                "CAST(:last_success_at AS timestamptz), :reading, :at)"),
                {"day": day, "watch_id": row["watch_id"], "tier": row["tier"], "state": row["state"], "site_total": row["site_total"],
                 "stored": row["stored"], "gap": row["gap"], "verdict": row["verdict"], "last_success_at": row["last_success_at"],
                 "reading": row["watch_id"] in readers, "at": at})


def snapshot(official: bool = True, *, now=now_beijing, sleep=time.sleep, reading=reading_now) -> dict:
    """做一份快照，返回最后一行 {"snapshot": true, "day", "rows", "must_ok", "must_total", "lint_failed", "reading_during_snapshot", ...}。"""
    found = plates.lint()
    lint_failed = bool(found["missing"] or found["extra"] or found["watches"] != found["in_plates"] or found["missing_years"])
    waited, readers = wait_for_readers(now=now, sleep=sleep, reading=reading)
    rows, total = coverage.table(official)
    at = now()
    write(records.fabric_engine(), at.date(), rows, readers, at)
    logger.info("coverage daily written: {} rows, {} still reading", len(rows), len(readers))
    return {"snapshot": True, "day": at.date().isoformat(), "rows": len(rows), "must_ok": total["must_ok"], "must_total": total["must_total"],
            "by_verdict": total["by_verdict"], "lint_failed": lint_failed, "missing_years": found["missing_years"],
            "reading_during_snapshot": readers, "waited_seconds": waited}
