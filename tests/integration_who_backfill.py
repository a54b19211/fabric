"""The WHO backfill over the real fabric library (isolated PostgreSQL): its legs are fetch runs, the receipt lands
in their coverage, and only the versions the backfill created are listed there as background."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from test_who_backfill import UNTIL, WhoStandIn

from fetch import rate
from fetch.sources import read_public
from ops.who_backfill import SINCE, Counts, backfill_who
from store import records
from store.migrations import runner
from store.record_models import FetchRequest



@pytest.fixture
def databases(monkeypatch):
    """A throwaway schema on the isolated test PostgreSQL with the fabric migrations applied (the fixture used to come
    from the publication tests, deleted with the graph in cd28b22)."""
    url = os.environ.get("DATAFABRIC_DATABASE_URL")
    if not url:
        pytest.skip("Explicit isolated PostgreSQL required")
    parsed = make_url(url)
    assert parsed.host == "127.0.0.1" and (parsed.port, parsed.database) in {
        (18436, "zk_fabric_test"), (18636, "zk_fabric_identity_test")}
    admin, name = create_engine(url), "test_who_backfill_" + uuid4().hex
    with admin.begin() as conn:
        conn.execute(text("CREATE SCHEMA " + name))
    target = create_engine(url, connect_args={"options": "-csearch_path=" + name})
    monkeypatch.setattr(records, "fabric_engine", lambda: target)
    runner.apply("fabric", target)
    try:
        yield None, target
    finally:
        target.dispose()
        with admin.begin() as conn:
            conn.execute(text("DROP SCHEMA " + name + " CASCADE"))
        admin.dispose()


@pytest.fixture(autouse=True)
def open_gate(monkeypatch):
    monkeypatch.setattr(rate, "wait_for_url", lambda url, **kw: None)


def test_backfill_runs_carry_the_background_mark_for_the_versions_they_created(databases, monkeypatch):
    _, target = databases
    who = WhoStandIn(monkeypatch, count=200)
    # a scheduled read adopted the first notice since 2024 before the backfill: it was first seen as new activity
    seed = FetchRequest(source_id="who_don", query="*", max_records=1, max_pages=1, updated_since=SINCE)
    run, _ = records.create_fetch(seed, "seed-scheduled-read")
    records.job_input(run.id, run.attempt)
    ordinary = records.finish_fetch(run.id, run.attempt, read_public(seed))
    assert "backfill" not in ordinary.coverage  # an ordinary run has no mark

    bounds = Counts(records=120, bytes=40 << 20, requests=20)
    receipt = backfill_who(UNTIL, bounds=bounds)
    assert receipt["stopped_by"] == "records_bound" and receipt["spent"]["records"] == 120
    runs = [records.read_run(r) for r in _backfill_run_ids(target)]
    assert [r.coverage["backfill"]["leg"] for r in runs] == [1, 2] and all(r.state == "partial" for r in runs)
    background = [v for r in runs for v in r.coverage["backfill"]["background_version_ids"]]
    adopted = [v for r in runs for v in r.version_ids]
    assert len(adopted) == 120 and len(background) == 119  # 120 read, one of them already adopted by the scheduled read
    assert set(adopted) - set(background) == set(ordinary.version_ids)
    assert runs[0].coverage["new_version_count"] == 99 and runs[0].coverage["same_version_count"] == 1
    requests = len(who.requests)
    assert backfill_who(UNTIL, bounds=bounds) == receipt and len(who.requests) == requests  # nothing sent again
    with target.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM fabric_versions")).scalar_one() == 120


def _backfill_run_ids(target):
    with target.begin() as conn:
        return [str(row[0]) for row in conn.execute(
            text("SELECT id FROM fabric_runs WHERE idempotency_key LIKE 'who-backfill:%' ORDER BY idempotency_key")
        )]
