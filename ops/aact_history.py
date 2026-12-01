"""M65：把 AACT 按月归档的小文件存成登记库试验的历史版本（fabric_registry_history）。

  python ops/aact_history.py manifest <归档目录>        问 AACT 每个月份对应哪份快照，写 <目录>/manifest.json（只读接口）
  python ops/aact_history.py plan <归档目录>            只读预演：每个月份会写多少行、总共多少；不连库
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/aact_history.py load <归档目录>   写库（FABRIC_DB 必须显式给）

只写 fabric_registry_history 这一张表，不碰 fabric_versions、fabric_sources 和任何序号；一个月份一个事务，先删这个月份
的旧行再写（可重跑）。归档目录里要有 aact-<YYYY-MM>.tsv（ops/aact_extract.py 的产出）。不打印密钥和连接串。
"""

import csv
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from store import registry_history as rh  # noqa: E402


def months_in(folder: Path) -> list[str]:
    return sorted(p.stem[len("aact-"):] for p in folder.glob("aact-????-??.tsv"))


def tsv_rows(path: Path):
    with open(path, encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f, delimiter="\t")


def _series(folder: Path, months):
    return [(m, tsv_rows(folder / f"aact-{m}.tsv")) for m in months]


def plan(folder: Path) -> dict:
    months = months_in(folder)
    counts = {m: 0 for m in months}
    for month, _row in rh.delta_rows(_series(folder, months)):
        counts[month] += 1
    return {"months": counts, "rows_total": sum(counts.values()), "table": "fabric_registry_history",
            "touches_version_feed": False}


def manifest(folder: Path) -> dict:
    from fetch import aact_archive

    months = months_in(folder)
    found = {}
    for m in months:
        snaps = aact_archive.list_monthly("flat", m + "-01", m + "-28")
        first = min(snaps, key=lambda s: s["created_at"])
        found[m] = {"id": first["id"], "created_at": first["created_at"], "size_bytes": first["size_bytes"]}
    (folder / "manifest.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"months": len(found)}


def load(folder: Path) -> dict:
    if os.environ.get("FABRIC_DB") not in ("fabric", "fabric_check"):
        return {"error": "FABRIC_DB must be given explicitly (fabric or fabric_check)"}
    from store.records import fabric_engine

    meta = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    months = months_in(folder)
    by_month: dict[str, list] = {m: [] for m in months}
    for month, row in rh.delta_rows(_series(folder, months)):
        by_month[month].append(row)
    engine = fabric_engine()
    written = {}
    for m in months:
        info = meta[m]
        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM fabric_registry_history WHERE archive_month = %s", (m,))
            raw = conn.connection.dbapi_connection
            with raw.cursor() as cur, cur.copy(
                "COPY fabric_registry_history (" + ", ".join(rh.COLUMNS) + ") FROM STDIN") as cp:
                for r in by_month[m]:
                    cp.write_row((r["nct_id"], m, r["status"], r["primary_completion_date"], r["enrollment"],
                                  r["phase"], r["lead_sponsor"], info["id"], info["created_at"],
                                  f"AACT flat 快照 {info['id']}（{info['created_at'][:10]}）", info["size_bytes"],
                                  rh.ORIGIN))
        written[m] = len(by_month[m])
    return {"written": written, "rows_total": sum(written.values())}


def main(argv) -> int:
    if len(argv) != 2 or argv[0] not in ("manifest", "plan", "load"):
        print(__doc__, file=sys.stderr)
        return 2
    out = {"manifest": manifest, "plan": plan, "load": load}[argv[0]](Path(argv[1]))
    print(json.dumps(out, ensure_ascii=False))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
