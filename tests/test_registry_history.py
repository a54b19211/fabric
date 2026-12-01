"""M65：登记库试验的历史版本（AACT 按月归档）。不连库、不出网。"""

import csv
import re
from pathlib import Path

from ops import aact_history, wipe
from store import registry_history as rh

ROOT = Path(__file__).resolve().parents[1]


def row(nct, status="RECRUITING", pcd="2027-01-31", enroll="100", phase="PHASE3", sponsor="Acme"):
    return {"nct_id": nct, "overall_status": status, "primary_completion_date": pcd, "enrollment": enroll,
            "phase": phase, "lead_sponsor": sponsor}


def test_old_title_case_and_new_upper_case_read_the_same():
    assert rh.norm_status("Active, not recruiting") == "ACTIVE_NOT_RECRUITING" == rh.norm_status("ACTIVE_NOT_RECRUITING")
    assert rh.norm_phase("Phase 1/Phase 2") == ["PHASE1", "PHASE2"] == rh.norm_phase("PHASE1/PHASE2")
    assert rh.norm_phase("Not Applicable") == ["NA"] and rh.norm_phase("") == []
    assert rh.tracked(row("N", status="Not yet recruiting", enroll=""))["enrollment"] is None


def test_unchanged_adjacent_months_are_not_stored_again():
    months = [
        ("2024-03", [row("A"), row("B")]),
        ("2024-06", [row("A"), row("B", status="TERMINATED")]),  # A 没变；B 变了
        ("2024-09", [row("A", status="recruiting".upper()), row("B", status="Terminated"), row("C")]),  # B 只是写法不同
    ]
    out = [(m, r["nct_id"]) for m, r in rh.delta_rows(months)]
    assert out == [("2024-03", "A"), ("2024-03", "B"), ("2024-06", "B"), ("2024-09", "C")]


def test_changes_say_the_month_range_and_the_source():
    rows = [
        {"archive_month": "2024-03", "status": "RECRUITING", "primary_completion_date": "2025-01-31", "enrollment": 10,
         "phase": ["PHASE3"], "lead_sponsor": "X"},
        {"archive_month": "2025-03", "status": "RECRUITING", "primary_completion_date": "2026-04-30", "enrollment": 10,
         "phase": ["PHASE3"], "lead_sponsor": "X"},
    ]
    (c,) = rh.changes(rows)
    assert (c["field"], c["from_month"], c["to_month"], c["precision"]) == ("primary_completion_date", "2024-03", "2025-03", "month")
    assert c["note"] == "按月归档，变化发生在某月到某月之间" and c["source"] == "来自 AACT（CTTI）"
    bridge = rh.bridge_to_current(rows, {**rows[1], "status": "TERMINATED"}, "2026-11")
    assert [(b["field"], b["to_month"], b["to_current"]) for b in bridge] == [("status", "2026-11", True)]
    assert rh.bridge_to_current([], {}, "2026-11") == []


def test_plan_counts_rows_without_touching_a_database(tmp_path):
    for month, rows in (("2024-03", [row("A"), row("B")]), ("2024-06", [row("A", pcd="2028-01-31"), row("B")])):
        with open(tmp_path / f"aact-{month}.tsv", "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(row("A")), delimiter="\t")
            w.writeheader()
            w.writerows(rows)
    got = aact_history.plan(tmp_path)
    assert got["months"] == {"2024-03": 2, "2024-06": 1} and got["rows_total"] == 3
    assert got["touches_version_feed"] is False


def test_the_history_never_enters_the_version_feed():
    """挡法：只写自己的表。代码里没有任何对 fabric_versions、fabric_sources、published_seq 的写，
    也没有读它们的地方；雷达读 fabric 靠来源（source_id）和 published_seq 的接口，这张表不在其中。"""
    code = (ROOT / "ops/aact_history.py").read_text(encoding="utf-8") + (ROOT / "store/registry_history.py").read_text(encoding="utf-8")
    assert not re.search(r"(INSERT INTO|UPDATE|DELETE FROM|FROM|JOIN)\s+fabric_(versions|sources|runs)", code)
    assert "UPDATE" not in code and "published_seq =" not in code
    assert "fabric_registry_history" in code
    for part in ("api", "run", "clean"):
        for path in (ROOT / part).rglob("*.py"):
            assert "fabric_registry_history" not in path.read_text(encoding="utf-8"), path


def test_migration_and_wipe_keep():
    sql = (ROOT / "store/migrations/versions/V063__registry_history.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS fabric_registry_history" in sql and "PRIMARY KEY (nct_id, archive_month)" in sql
    assert "fabric_registry_history" in wipe.KEEP


def test_spellings_that_changed_between_archives_do_not_count_as_changes():
    assert rh.norm_status("Unknown status") == "UNKNOWN" == rh.norm_status("UNKNOWN")
    assert rh.norm_phase("Early Phase 1") == ["EARLY_PHASE1"] == rh.norm_phase("EARLY_PHASE1")


def _stored(nct, month, status, pcd="2027-01-31"):
    return {"nct_id": nct, "archive_month": month, "snapshot_id": 1, "snapshot_created_at": f"{month}-01T06:00:00Z",
            "archive_file": "AACT flat", "status": status, "primary_completion_date": pcd, "enrollment": 10,
            "phase": ["PHASE3"], "lead_sponsor": "X", "origin": rh.ORIGIN}


def test_series_gives_versions_and_changes_each_with_the_precision_and_source():
    got = rh.series_of([_stored("N1", "2025-06", "TERMINATED"), _stored("N1", "2025-03", "RECRUITING")])
    v = got["N1"]["versions"]
    assert [x["archive_month"] for x in v] == ["2025-03", "2025-06"]
    assert all(x["precision"] == "month" and x["source"] == "来自 AACT（CTTI）" and x["note"].startswith("按月归档") for x in v)
    (c,) = got["N1"]["changes"]
    assert (c["field"], c["old"], c["new"], c["from_month"], c["to_month"]) == ("status", "RECRUITING", "TERMINATED", "2025-03", "2025-06")


def test_the_read_route_needs_the_read_token_and_answers_from_the_series(monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import app

    monkeypatch.setenv("DATAFABRIC_READ_TOKEN", "t-read")
    monkeypatch.setattr(rh, "series", lambda ids: {"source": rh.CITE, "trials": {i: {"versions": [], "changes": []} for i in ids}})
    client = TestClient(app)
    assert client.get("/api/fabric/registry-history", params={"nct_ids": "N1"}).status_code == 401
    ok = client.get("/api/fabric/registry-history", params={"nct_ids": ["N1", "N2"]}, headers={"Authorization": "Bearer t-read"})
    assert ok.status_code == 200 and sorted(ok.json()["trials"]) == ["N1", "N2"] and ok.json()["source"] == "来自 AACT（CTTI）"
