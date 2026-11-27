"""M40-R3、R4 真库测试：ops/wipe.py 的 export 和 wipe 在隔离库 fabric_check 上跑（会清空隔离库，库里原来的东西不留）。

怎么跑（不进平常的整目录单测，文件名不是 test_ 开头；一定经 scripts/fabric.sh，库名显式给）：
  FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest -o addopts= -q -p no:cacheprovider tests/integration_wipe.py
库名不是 fabric_check（FABRIC_DB 或连接串指向别的库）：每个用例都报错（不是跳过），一行都不写、不删。
真的：隔离库、ops/wipe.py 的命令行（子进程）、TRUNCATE。造的数据只有几行版本、一条运行记录、一条计划状态和一张 postgres 属主的 ct_stage
（和正式库上那两张手工表同样的属主，走"应用账号删不了、改走 sudo -u postgres"那条路；没有 sudo 就跳过这一个用例）。
闸门（正式库才查）用临时目录里造的结果文件在进程内测，不连库。
"""

import csv
import gzip
import hashlib
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from ops import wipe
from store import records

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "who_don"  # 隔离库的 fabric_sources 里本来就有的来源（版本表有外键指向它）
KEPT = ("fabric_sources", "fabric_source_switch_log", "fabric_source_lifecycle", "fabric_schema_ledger_events")


def refusal(env) -> str | None:
    """不是隔离库就给原因：FABRIC_DB 和连接串指向的库名都得是 fabric_check。"""
    try:
        database = make_url(env.get("DATAFABRIC_DATABASE_URL", "")).database
    except Exception:  # noqa: BLE001 -- 没配、格式不对
        database = None
    if env.get("FABRIC_DB") != "fabric_check" or database != "fabric_check":
        return "not_the_check_database"
    return None


@pytest.fixture(autouse=True)
def check_database_only():
    """库名不是 fabric_check：报错（不是跳过），在碰库之前。"""
    why = refusal(os.environ)
    if why:
        pytest.fail(f"{why}: 这个测试只许连隔离库 fabric_check（FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest ...）", pytrace=False)


def run_wipe(*args, env=None):
    """跑 ops/wipe.py：返回（退出码, 最后一行 JSON）。"""
    done = subprocess.run([sys.executable, "ops/wipe.py", *args], cwd=ROOT, env=env or os.environ, capture_output=True, text=True, timeout=300)
    return done.returncode, json.loads(done.stdout.strip().splitlines()[-1])


def query(sql, **params):
    with records.fabric_engine().connect() as conn:
        return conn.execute(text(sql), params).all()


def seed(token):
    """三个版本（前两个被后一个顶替，库里一条记录只许一个现行版本）：同一条记录同一个指纹读了两次（时间不同），另一个指纹一次；加一条运行记录、一条计划状态。"""
    record = f"wipe-{token}"
    rows = [("a", "f1", "2026-01-02 00:00:00+00"), ("b", "f1", "2026-01-01 00:00:00+00"), ("c", "f2", "2026-03-01 00:00:00+00")]
    with records.fabric_engine().begin() as conn:
        for number, (tag, fingerprint, seen) in enumerate(rows, start=1):
            conn.execute(text(
                "INSERT INTO fabric_versions (version_id, source_id, is_demo, source_record_id, record_kind, first_seen_at, received_at, "
                "published_seq, payload, fingerprint, replaced_by) VALUES (:v, :s, false, :r, 'document', :seen, :seen, :seq, '{}'::jsonb, :fp, :next)"),
                {"v": hashlib.sha256(f"{token}{tag}".encode()).hexdigest(), "s": SOURCE, "r": record, "seen": seen,
                 "seq": uuid.UUID(token).int % 10**9 * 10 + number, "fp": fingerprint * 32,
                 "next": hashlib.sha256(f"{token}{rows[number][0]}".encode()).hexdigest() if number < len(rows) else None})
        conn.execute(text("INSERT INTO fabric_runs (id, source_id, is_demo, kind, state, idempotency_key, request_payload, scope_description) "
                          "VALUES (gen_random_uuid(), :s, false, 'fetch', 'completed', :k, '{}'::jsonb, 'wipe test')"), {"s": SOURCE, "k": f"wipe-{token}"})
        conn.execute(text("INSERT INTO fabric_source_watches (watch_key, watch_id) VALUES (:k, 'wipe-test')"), {"k": f"source-watch:{token}"})
    return record


def count(table):
    return query(f"SELECT count(*) FROM {table}")[0][0]


def prepared(tmp_path, dump_bytes=b"dump"):
    """目录里放一个假的 fabric.dump（wipe 只核在不在、多大，不读内容）。"""
    (tmp_path / "fabric.dump").write_bytes(dump_bytes)
    return tmp_path


def test_export_writes_first_seen_and_manifest(tmp_path):
    token = str(uuid.uuid4())
    record = seed(token)
    prepared(tmp_path)
    code, last = run_wipe("export", "--dir", str(tmp_path))
    assert code == 0 and "error" not in last
    with gzip.open(tmp_path / "first_seen.csv.gz", "rt", encoding="utf-8", newline="") as handle:
        lines = list(csv.reader(handle))
    assert lines[0] == ["source_id", "source_record_id", "fingerprint", "first_seen_at"]
    mine = {line[2]: line[3] for line in lines[1:] if line[1] == record}
    assert mine == {"f1" * 32: "2026-01-01T00:00:00+00:00", "f2" * 32: "2026-03-01T00:00:00+00:00"}  # 同一指纹取最早的
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["db"] == "fabric_check" and manifest["day"] == datetime.now().date().isoformat()
    assert manifest["versions_by_source"][SOURCE] >= 3 and sum(manifest["versions_by_source"].values()) == last["versions"]
    by_name = {f["name"]: f for f in manifest["files"]}
    assert sorted(by_name) == ["fabric.dump", "first_seen.csv.gz"]
    assert by_name["first_seen.csv.gz"]["rows"] == len(lines) - 1 == last["first_seen_rows"]
    assert by_name["fabric.dump"]["rows"] is None
    for name, entry in by_name.items():
        data = (tmp_path / name).read_bytes()
        assert entry["bytes"] == len(data) and entry["sha256"] == hashlib.sha256(data).hexdigest()


def test_export_needs_a_dump_that_is_not_empty(tmp_path):
    code, last = run_wipe("export", "--dir", str(tmp_path))
    assert code != 0 and last["error"] == "dump_missing_or_empty"
    (tmp_path / "fabric.dump").write_bytes(b"")
    code, last = run_wipe("export", "--dir", str(tmp_path))
    assert code != 0 and last["error"] == "dump_missing_or_empty"
    assert not (tmp_path / "manifest.json").exists()


def test_wipe_refuses_and_leaves_the_data(tmp_path):
    seed(str(uuid.uuid4()))
    before = count("fabric_versions")
    prepared(tmp_path)
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")[1]["error"] == "manifest_unreadable"
    assert run_wipe("export", "--dir", str(tmp_path))[0] == 0
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric")[1]["error"] == "confirm_mismatch"
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "somewhere")[1]["error"] == "confirm_mismatch"
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(json.dumps({**manifest, "db": "fabric"}), encoding="utf-8")
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")[1]["error"] == "manifest_db_mismatch"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "fabric.dump").write_bytes(b"dump plus")  # 大小和清单不一致
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")[1]["error"] == "file_size_mismatch"
    (tmp_path / "fabric.dump").unlink()
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")[1]["error"] == "file_missing"
    assert count("fabric_versions") == before


def test_wipe_needs_the_database_named_and_matching(tmp_path):
    seed(str(uuid.uuid4()))
    before = count("fabric_versions")
    prepared(tmp_path)
    assert run_wipe("export", "--dir", str(tmp_path))[0] == 0
    without = {k: v for k, v in os.environ.items() if k != "FABRIC_DB"}
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check", env=without)[1]["error"] == "FABRIC_DB_required"
    pointed_wrong = {**os.environ, "FABRIC_DB": "fabric"}  # 连接串指向的是 fabric_check
    assert run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric", env=pointed_wrong)[1]["error"] == "FABRIC_DB_mismatch"
    assert count("fabric_versions") == before


def test_wipe_clears_everything_but_the_switches_and_the_ledger(tmp_path):
    seed(str(uuid.uuid4()))
    created = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "fabric_check", "-c",
                              "DROP TABLE IF EXISTS ct_stage; CREATE TABLE ct_stage (id int)"], cwd="/", capture_output=True)
    if created.returncode != 0:
        pytest.skip("没有 sudo -u postgres，ct_stage 那一条没法造")
    kept_before = {table: count(table) for table in KEPT}
    assert kept_before["fabric_sources"] > 0 and kept_before["fabric_schema_ledger_events"] > 0
    prepared(tmp_path)
    assert run_wipe("export", "--dir", str(tmp_path))[0] == 0
    code, last = run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")
    assert code == 0 and last["ok"] is True and "fabric_versions" in last["tables"] and last["dropped"] == ["ct_stage"]
    assert not set(last["tables"]) & set(KEPT)
    for table in last["tables"]:
        assert count(table) == 0, table
    assert {table: count(table) for table in KEPT} == kept_before
    assert query("SELECT count(*) FROM pg_catalog.pg_tables WHERE tablename IN ('ct_stage', 'ct_recs')")[0][0] == 0
    tables = {t for (t,) in query("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'")}
    assert tables == set(last["tables"]) | set(KEPT)  # 没有漏掉的表
    again = run_wipe("wipe", "--dir", str(tmp_path), "--confirm", "fabric_check")  # 空库上再清一遍也行
    assert again[0] == 0 and again[1]["dropped"] == []


def ready_file(directory, name, tier="must", ready=True, raw=None):
    (directory / name).write_text(raw if raw is not None else json.dumps({"summary": {"tier": tier, "ready": ready}, "rows": []}), encoding="utf-8")


NOW = datetime(2026, 11, 29, 12, 0)


def test_gate_must_only_refuses_without_a_must_result(tmp_path):
    assert wipe.ready_problem(NOW, tmp_path)["error"] == "not_ready"  # 一份都没有
    ready_file(tmp_path, "ready-20261129-1100-watch-cde-zdyz.json", tier="watch", ready=True)  # 只有 --watch 的 true
    ready_file(tmp_path, "ready-20261129-1000-should.json", tier="should", ready=True)  # 别的档的 true
    assert wipe.ready_problem(NOW, tmp_path)["error"] == "not_ready"


def test_gate_must_only_a_later_watch_false_does_not_close_it(tmp_path):
    ready_file(tmp_path, "ready-20261129-0900.json", ready=True)
    ready_file(tmp_path, "ready-20261129-1100-watch-cde-zdyz.json", tier="watch", ready=False)
    assert wipe.ready_problem(NOW, tmp_path) is None


def test_gate_takes_the_latest_must_by_file_name_time(tmp_path):
    ready_file(tmp_path, "ready-20261129-0800.json", ready=True)
    ready_file(tmp_path, "ready-20261129-1000.json", ready=False)  # 最近的必采整档是 false：拒绝，不往下找旧的 true
    assert wipe.ready_problem(NOW, tmp_path)["error"] == "not_ready"
    ready_file(tmp_path, "ready-20261129-1030.json", ready=True)
    assert wipe.ready_problem(NOW, tmp_path) is None


def test_gate_refuses_when_the_newest_file_cannot_be_read(tmp_path):
    ready_file(tmp_path, "ready-20261129-0800.json", ready=True)
    ready_file(tmp_path, "ready-20261129-1000.json", raw="{ not json")
    assert wipe.ready_problem(NOW, tmp_path)["error"] == "not_ready"  # 读不了的那份可能就是没写完的必采整档
    ready_file(tmp_path, "ready-20261129-1100.json", ready=True)  # 重跑闸门，新结果排最前
    assert wipe.ready_problem(NOW, tmp_path) is None


def test_gate_is_48_hours_by_the_file_name_time_not_the_modified_time(tmp_path):
    ready_file(tmp_path, "ready-20261127-1200.json", ready=True)
    os.utime(tmp_path / "ready-20261127-1200.json", (NOW.timestamp(), NOW.timestamp()))  # 拷贝过：修改时间是刚才
    assert wipe.ready_problem(datetime(2026, 11, 29, 12, 0), tmp_path) is None  # 正好 48 小时
    assert wipe.ready_problem(datetime(2026, 11, 29, 12, 1), tmp_path)["error"] == "ready_too_old"
