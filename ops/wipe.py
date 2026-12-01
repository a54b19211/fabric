"""M40 清库（fabric 这一半）：export 写"首次看到时间"和清单，wipe 清库。

两个子命令，一律经 scripts/fabric.sh（G9），最后一行是一行 JSON（G4），成功退出码 0，拒绝或失败退出码 2：
  scripts/fabric.sh run ops/wipe.py export --dir <目录>                       只读（M40-R3）；不给 FABRIC_DB 连正式库
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/wipe.py wipe --dir <目录> --confirm <库名>     清库（M40-R4）；FABRIC_DB 必须显式给

export 写两样：
  first_seen.csv.gz   列 source_id, source_record_id, fingerprint, first_seen_at；每个（来源、记录号、指纹）取最早的时间。
                      这只是"首次看到的时间"，不是版本。指纹是空的行，指纹那一列写空串。
  manifest.json       {"db", "day", "versions_by_source": {来源: 条数}, "files": [{"name", "bytes", "rows", "sha256"}]}
                      files 列目录里的 first_seen.csv.gz 和全部 *.dump（.dump 的 rows 是 null）。
  连的是正式库（fabric）：fabric.dump、bioradar.dump、atlas_objects_claims.dump 三个缺一个或是空的，报错退出；
  连的是隔离库（fabric_check）：只要求 fabric.dump。备份由人先做（M40-R2），这里只核在不在、不是空的。

wipe 先核、再清，核不过一条都不动：
  1. FABRIC_DB 显式给了、并且就是连接串指向的库（recollect.db_refusal，和重采是同一个检查）；--confirm 的值等于这个库名，只许 fabric 或 fabric_check。
  2. manifest.json 的库名等于当前库；清单里的文件都在、大小一致；
     正式库还要：三个 dump 都在清单里且不是空的；最近一份必采整档的闸门结果是 true 且不超过 48 小时（取法同 M39-R4，见 ready_problem）。
  3. 清：库里除"来源开关表、迁移账本"以外的全部表（版本、各派生表、附件关联、运行记录、计划状态、索引待办……）一条 TRUNCATE，
     一个事务，序号从头排；11-26 手工建的 ct_stage、ct_recs 两张临时表删掉（它们的属主是 postgres，应用账号删不了时，
     由本程序经 sudo -u postgres 删这两张固定名字的表）。原件文件目录不动。
一起清：fabric_coverage_daily（M44 每日对账表，清库后历史没有意义；wipe_tables 取「除保留表以外全部」，不用另列）。
不清：fabric_sources（来源开关）、fabric_source_switch_log（开关记录）、fabric_source_lifecycle（只追加的来源生命周期，触发器本来也不许清）、
  fabric_schema_ledger_events（迁移账本）。
"""

import argparse
import csv
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from ops import recollect  # noqa: E402  say、db_refusal、ALLOWED_DB、READY_DIR 都用重采的，不复制一份

PROD, CHECK = "fabric", "fabric_check"
FIRST_SEEN = "first_seen.csv.gz"
MANIFEST = "manifest.json"
PROD_DUMPS = ("fabric.dump", "bioradar.dump", "atlas_objects_claims.dump")
CHECK_DUMPS = ("fabric.dump",)
KEEP = ("fabric_sources", "fabric_source_switch_log", "fabric_source_lifecycle", "fabric_schema_ledger_events",
        "fabric_registry_history")  # 历史版本取自 AACT 归档，不是采集结果，清库不清
TEMP_TABLES = ("ct_stage", "ct_recs")  # 11-26 手工建的临时表
READY_MAX_AGE = timedelta(hours=48)
READY_NAME = re.compile(r"^ready-(\d{8}-\d{4})(-.+)?\.json$")  # 必采整档没有后缀；--watch、别的档多一段 -<档位或 watch-id>
FIRST_SEEN_SQL = ("SELECT source_id, source_record_id, COALESCE(fingerprint, ''), min(first_seen_at) FROM fabric_versions "
                  "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3")
say = recollect.say


def refuse(code: str, **more) -> int:
    say({"error": code, **more})
    return 2


def reject(problem: dict) -> int:
    say(problem)
    return 2


def required_dumps(db: str) -> tuple:
    return PROD_DUMPS if db == PROD else CHECK_DUMPS


def dump_problem(db: str, directory: Path) -> dict | None:
    """必须的备份文件缺一个或是空的，给原因（M40-R3）。"""
    for name in required_dumps(db):
        path = directory / name
        if not path.is_file() or path.stat().st_size == 0:
            return {"error": "dump_missing_or_empty", "name": name}
    return None


def stamp_of(path: Path) -> datetime | None:
    """结果文件名里的时间；不是闸门存的名字的返回 None。"""
    found = READY_NAME.match(path.name)
    return datetime.strptime(found.group(1), "%Y%m%d-%H%M") if found else None


def ready_problem(now: datetime, directory: Path | None = None) -> dict | None:
    """正式库的闸门（M40-R4，取法同 M39-R4）：READY_DIR 下 ready-*.json 按文件名里的时间从新到旧一份份看。
    别的档和 --watch 的（summary.tier 不是 must）跳过；第一份必采整档决定：ready 是 true 且不超过 48 小时才放行。
    在它之前碰到读不了的，一律拒绝，不往下找更旧的；没有必采整档的，拒绝。48 小时按文件名里的时间算。"""
    files = [(stamp_of(p), p) for p in (directory or recollect.READY_DIR).glob("ready-*.json")]
    for when, path in sorted(((w, p) for w, p in files if w), key=lambda x: (x[0], x[1].name), reverse=True):
        try:
            summary = json.loads(path.read_text(encoding="utf-8")).get("summary") or {}
            tier, ready = summary.get("tier"), summary.get("ready")
        except (OSError, ValueError, AttributeError):
            return {"error": "not_ready", "file": path.name}  # 最新的一份读不了：不当它过了
        if tier != "must":
            continue
        if ready is not True:
            return {"error": "not_ready", "file": path.name}
        if now - when > READY_MAX_AGE:
            return {"error": "ready_too_old", "file": path.name}
        return None
    return {"error": "not_ready", "file": None}


def file_entry(path: Path, rows) -> dict:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return {"name": path.name, "bytes": path.stat().st_size, "rows": rows, "sha256": digest.hexdigest()}


def write_first_seen(conn, directory: Path) -> int:
    """first_seen.csv.gz：先写 .part，写完再改名；返回行数（不含表头）。"""
    part = directory / (FIRST_SEEN + ".part")
    rows = 0
    with gzip.open(part, "wt", encoding="utf-8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["source_id", "source_record_id", "fingerprint", "first_seen_at"])
        for source_id, record_id, fingerprint, first_seen in conn.execute(text(FIRST_SEEN_SQL)):
            writer.writerow([source_id, record_id, fingerprint, first_seen.astimezone(timezone.utc).isoformat()])
            rows += 1
    os.replace(part, directory / FIRST_SEEN)
    return rows


def export_into(conn, directory: Path, db: str) -> dict:
    """一个只读的快照里写 csv 和清单，两边的数字对得上。"""
    rows = write_first_seen(conn, directory)
    by_source = {s: n for s, n in conn.execute(text("SELECT source_id, count(*) FROM fabric_versions GROUP BY 1 ORDER BY 1"))}
    files = [file_entry(directory / FIRST_SEEN, rows)]
    files += [file_entry(p, None) for p in sorted(directory.glob("*.dump"))]
    manifest = {"db": db, "day": date.today().isoformat(), "versions_by_source": by_source, "files": files}
    (directory / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, "db": db, "versions": sum(by_source.values()), "first_seen_rows": rows, "files": len(files)}


def run_export(args) -> int:
    directory = Path(args.dir)
    if os.environ.get("FABRIC_DB"):  # 给了就得和连接串一致；不给连正式库（只读命令，G9）
        bad = recollect.db_refusal(os.environ)
        if bad:
            return reject(bad)
    if not directory.is_dir():
        return refuse("dir_missing")
    from store import records

    with records.fabric_engine().connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True, stream_results=True) as conn:
        db = conn.execute(text("SELECT current_database()")).scalar()
        if db not in recollect.ALLOWED_DB:
            return refuse("db_not_allowed")
        bad = dump_problem(db, directory)
        if bad:
            return reject(bad)
        say(export_into(conn, directory, db))
    return 0


def manifest_problem(directory: Path, db: str) -> dict | None:
    """清单对不对：库名、文件都在、大小一致；这个库必须的备份文件都在清单里且不是空的。"""
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        files = manifest["files"]
        names = [entry["name"] for entry in files]
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "manifest_unreadable"}
    if manifest.get("db") != db:
        return {"error": "manifest_db_mismatch", "manifest_db": manifest.get("db"), "db": db}
    for entry in files:
        path = directory / entry["name"]
        if Path(entry["name"]).name != entry["name"] or not path.is_file():
            return {"error": "file_missing", "name": entry["name"]}
        if path.stat().st_size != entry.get("bytes"):
            return {"error": "file_size_mismatch", "name": entry["name"]}
    for name in required_dumps(db):
        if name not in names:
            return {"error": "dump_not_in_manifest", "name": name}
    return dump_problem(db, directory)


def wipe_tables(conn) -> list:
    """库里要清的表（pg_tables：应用账号没有权限的表也列出来，information_schema 会藏起来）：public 下全部表，去掉保留的和两张临时表（临时表另删）。"""
    rows = conn.execute(text("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public' ORDER BY 1"))
    return [name for (name,) in rows if name not in KEEP and name not in TEMP_TABLES]


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def drop_temp_tables(engine, db: str) -> list:
    """删 ct_stage、ct_recs（有才删）。先用应用账号；它不是属主、删不了，就经 sudo -u postgres 删这两个固定名字。"""
    from sqlalchemy.exc import ProgrammingError

    with engine.connect() as conn:
        present = [n for (n,) in conn.execute(text("SELECT tablename FROM pg_catalog.pg_tables "
                                                             "WHERE schemaname = 'public' ORDER BY 1")) if n in TEMP_TABLES]
    for name in present:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"DROP TABLE {quote(name)}"))
        except ProgrammingError:
            subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", db, "-c",
                            f"DROP TABLE IF EXISTS {quote(name)}"], cwd="/", check=True, capture_output=True)
    return present


def truncate_all(engine, tables: list) -> None:
    """一个事务、一条 TRUNCATE、序号从头排；清完核一遍每张表都是 0 行，不是就回滚。"""
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '15s'"))
        conn.execute(text("TRUNCATE TABLE " + ", ".join(quote(t) for t in tables) + " RESTART IDENTITY"))
        left = [t for t in tables if conn.execute(text(f"SELECT EXISTS (SELECT 1 FROM {quote(t)})")).scalar()]
        if left:
            raise RuntimeError("not_empty: " + ",".join(left))


def run_wipe(args) -> int:
    bad = recollect.db_refusal(os.environ)  # G9：写库的命令必须显式给 FABRIC_DB
    if bad:
        return reject(bad)
    db = os.environ["FABRIC_DB"]
    if args.confirm != db or args.confirm not in (PROD, CHECK):
        return refuse("confirm_mismatch", db=db)
    directory = Path(args.dir)
    bad = manifest_problem(directory, db) or (ready_problem(datetime.now()) if db == PROD else None)
    if bad:
        return reject(bad)
    from store import records

    engine = records.fabric_engine()
    try:
        with engine.connect() as conn:
            if conn.execute(text("SELECT current_database()")).scalar() != db:
                return refuse("db_mismatch")
            tables = wipe_tables(conn)
        dropped = drop_temp_tables(engine, db)
        truncate_all(engine, tables)
    except Exception as exc:  # noqa: BLE001 -- 只给类名，不带连接信息
        return refuse("wipe_failed", kind=type(exc).__name__)
    say({"ok": True, "db": db, "truncated": len(tables), "tables": tables, "dropped": dropped, "kept": list(KEEP)})
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="清库（经 scripts/fabric.sh run；wipe 的 FABRIC_DB 必须显式给）")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export", help="写 first_seen.csv.gz 和 manifest.json（只读）")
    export.add_argument("--dir", required=True)
    wipe = sub.add_parser("wipe", help="核清单和闸门，清库")
    wipe.add_argument("--dir", required=True)
    wipe.add_argument("--confirm", required=True, help="必须等于当前连的库名（fabric 或 fabric_check）")
    args = parser.parse_args(argv)
    return run_export(args) if args.command == "export" else run_wipe(args)


if __name__ == "__main__":
    sys.exit(main())
