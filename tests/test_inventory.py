"""M55：家底页每日快照（fetch/inventory.py、ops/inventory.py、接口）。不连库、不出网：库查询换成桩，官方请求换成桩。
真库上的 SQL 在 tests/integration_inventory.py（隔离库）。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import OperationalError

from fetch import coverage, inventory, plates, source_refresh
from store import records

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def coverage_rows(**stored):
    """每个计划一行对账（只填快照要用的几项）；stored 里给的入口有数，其余是 0 且 not_read。"""
    rows = []
    for watch in source_refresh.catalog_watches():
        n = stored.get(watch.id.replace("-", "_"), 0)
        rows.append({"watch_id": watch.id, "tier": plates.tier_of(watch.id), "state": "idle" if n else None, "site_total": None,
                     "stored": n, "dup_rows": None, "skipped": None, "unread": None, "gap": None, "bottom_reached_at": None,
                     "last_success_at": None, "verdict": "unknown" if n else "not_read"})
    return rows


@pytest.fixture
def stubbed(monkeypatch):
    """库换成桩：对账表固定，库查询（_run）按语句内容给固定行；记下执行过的语句。"""
    seen = []
    monkeypatch.setattr(coverage, "table", lambda official=False: (coverage_rows(ct_drug_trials=7, fda_crl=3), {}))
    monkeypatch.setattr(records, "fabric_engine", lambda: object())

    def run(engine, sql, params):
        seen.append(sql)
        if "min(d)" in sql:
            return [{"entry": None, "lo": "2015-01-01", "hi": "2026-11-20"}]
        if "row_number()" in sql:
            return [{"version_id": "a" * 64, "entry": None, "d": "2026-11-20"}, {"version_id": "b" * 64, "entry": None, "d": None}]
        if "SELECT version_id, source_record_id" in sql:
            return [{"version_id": "a" * 64, "source_record_id": "NCT1", "title": "", "url": "https://x/NCT1", "body": "简介",
                     "trial_id": "NCT1", "official_title": "A study", "attachments": None},
                    {"version_id": "b" * 64, "source_record_id": "r2", "title": "有标题", "url": "https://x/r2", "body": None,
                     "trial_id": None, "official_title": None, "attachments": ["https://x/f/a.pdf"]}]
        if "SELECT source_record_id, payload->>'title'" in sql:
            return [{"source_record_id": "https://x/f/a.pdf", "title": "附件一"}]
        if "payload - 'raw_content'" in sql:
            return [{"p": {"facts": {"trial_id": "NCT1", "design_info": {"allocation": "R"}}, "source_url": "u", "title": "t",
                           "first_seen_at": "2026-11-01", "fingerprint": "zz"}}]
        return []

    monkeypatch.setattr(inventory, "_run", run)
    return seen


def test_snapshot_numbers_are_the_coverage_numbers(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    by_id = {row["watch_id"]: row for row in snap["watches"]}
    assert len(by_id) == len(source_refresh.catalog_watches())
    assert by_id["ct-drug-trials"]["stored"] == 7 and by_id["fda-crl"]["stored"] == 3
    assert sum(row["stored"] for row in snap["watches"]) == 10  # 对账的 stored 原样，没有另数
    assert by_id["hkex"]["stored"] == 0 and by_id["hkex"]["verdict"] == "not_read"
    assert by_id["ct-drug-trials"]["scheduled"] is True and by_id["hkex"]["scheduled"] is False  # 默认只调度必采档
    assert by_id["ct-drug-trials"]["earliest_date"] == "2015-01-01" and by_id["hkex"]["earliest_date"] is None


def test_samples_untitled_trial_and_attachment_names(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    first, second = snap["samples"]["ct-drug-trials"]
    assert first["title"] == "NCT1 A study" and first["rank"] == 1 and first["body_head"] == "简介"
    assert second["title"] == "有标题" and second["attachments"] == ["附件一"] and second["dated"] is None
    assert snap["samples"]["hkex"] == []  # 没有数的入口没有样例，也不是 None


def test_record_keys_only_facts_plus_three_outer_keys(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    keys = {row["watch_id"]: row["record_keys"] for row in snap["watches"]}["ct-drug-trials"]
    assert "facts.trial_id" in keys and "facts.design_info.allocation" in keys
    assert {"source_url", "first_seen_at"} <= set(keys) and "source_updated_at" not in keys  # 没值的不记
    assert not [k for k in keys if k.split(".")[0] not in ("facts", "source_url", "first_seen_at", "source_updated_at")]


def test_a_timeout_falls_back_to_insert_order_and_never_blanks(monkeypatch, stubbed):
    inner = inventory._run

    def run(engine, sql, params):
        if "min(d)" in sql or "row_number()" in sql:
            raise OperationalError("select", {}, Exception("canceling statement due to statement timeout"))
        if "ORDER BY published_seq DESC LIMIT" in sql:
            return [{"version_id": "a" * 64, "entry": None}]
        return inner(engine, sql, params)

    monkeypatch.setattr(inventory, "_run", run)
    snap = inventory.build_snapshot(official=False, now=NOW)
    by_id = {row["watch_id"]: row for row in snap["watches"]}
    assert by_id["ct-drug-trials"]["earliest_date"] is None  # 日期留空，页面用清单里的字
    assert [s["dated"] for s in snap["samples"]["ct-drug-trials"]] == [None] and snap["samples"]["ct-drug-trials"][0]["title"]
    assert {e["step"] for e in snap["errors"]} == {"spans", "samples"}


def test_official_total_failure_reuses_last_total_and_never_invents(stubbed):
    row = lambda: [r for r in coverage_rows(ct_drug_trials=7, fda_enforcement=2) if r["watch_id"] in inventory.API_WATCHES]  # noqa: E731
    watches = {w.id: w for w in source_refresh.catalog_watches()}
    got = inventory.official_totals(row(), watches, {"ct-drug-trials": 10}, ask=lambda watch: None)
    by_id = {r["watch_id"]: r for r in got}
    assert by_id["ct-drug-trials"]["site_total"] == 10 and by_id["ct-drug-trials"]["gap"] == 3  # 沿用上次，差 = 10 − 7
    assert by_id["fda-enforcement"]["site_total"] is None and by_id["fda-enforcement"]["gap"] is None  # 从来没有过：留空
    asked = []
    got = inventory.official_totals(row(), watches, {}, ask=lambda watch: asked.append(watch.id) or 7)
    assert asked == ["ct-drug-trials", "fda-enforcement"]  # 各 1 个请求
    assert {r["watch_id"]: r["gap"] for r in got}["ct-drug-trials"] == 0


def test_the_rules_file_puts_the_trial_exception_on_its_row():
    assert inventory.date_fields(["ct-drug-trials"]) == ["source_updated_at"]
    assert inventory.date_fields(["cde-work", "cde-policy"]) == ["source_published_at", "event_time"]
    assert "source_updated_at" in inventory.date_sql(["source_updated_at"])


def test_failed_write_leaves_the_old_snapshot(monkeypatch):
    class Boom:
        def begin(self):
            raise RuntimeError("no db")

    with pytest.raises(RuntimeError):
        inventory.write_snapshot(Boom(), {"watches": [], "samples": {}})


def test_inventory_route_is_registered_and_read_only():
    from api.main import app

    routes = {(r.path, tuple(sorted(r.methods))) for r in app.routes if hasattr(r, "methods")}
    assert ("/api/fabric/collection/inventory", ("GET",)) in routes
