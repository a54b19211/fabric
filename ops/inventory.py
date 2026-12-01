"""家底页的每日快照（M55-R2）：算一次写进两张小表，看一眼，和 M35 对账核一遍。

怎么跑（仓库根目录，经 scripts/fabric.sh；会写库的 snapshot 要求显式给 FABRIC_DB）：
  FABRIC_DB=fabric scripts/fabric.sh run ops/inventory.py snapshot
      算并写一份快照。每个入口的数字抄 M35 对账（fetch/coverage.py · table()），另算最早最晚日期和最新 20 条样例。
      ct-drug-trials、fda-enforcement 两个入口各发 1 个官方请求数站上总数（对外请求，不重试）；--no-official 不发。
      最后一行 {"snapshot_at","watches","stored_total","sample_rows","errors"}。出错整个回滚，退出码 1，旧快照不动。
  scripts/fabric.sh run ops/inventory.py show
      只读：打印快照里每个入口一行，最后一行 {"snapshot_at","watches","stored_total"}。
  scripts/fabric.sh run ops/inventory.py check
      只读：现算一次 M35 对账，逐入口比快照里的 stored。最后一行 {"watches","mismatch":[...],"equal":bool}，不等退出码 1。
      比的时候不能有采集在写，否则 stored 会因为新写进来的而对不上（A1）。
要采集结束以后再跑；M42、M43 采集夜收尾时由项目经理手动跑一次。定时器文件在 ops/systemd/，没有安装、没有启用。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def say(data) -> None:
    print(json.dumps(data, ensure_ascii=False, default=str), flush=True)


def run_snapshot(official: bool) -> int:
    import os

    from fetch import inventory

    if os.environ.get("FABRIC_DB") not in ("fabric", "fabric_check"):
        say({"error": "FABRIC_DB_required", "detail": "会写库的命令要显式给 FABRIC_DB=fabric 或 fabric_check"})
        return 2
    try:
        say(inventory.snapshot(official=official))
    except Exception as exc:  # noqa: BLE001 -- 只打印错误类型，不带连接串
        say({"error": type(exc).__name__})
        return 1
    return 0


def run_show() -> int:
    from fetch import inventory, reconcile

    snap = inventory.read()
    for row in snap["watches"]:
        say(row)
    say({"snapshot_at": snap["snapshot_at"], "watches": len(snap["watches"]), "stored_total": reconcile.stored_sum(snap["watches"])})
    return 0


def run_check() -> int:
    from fetch import coverage, inventory

    snap = {row["watch_id"]: row["stored"] for row in inventory.read()["watches"]}
    rows, _ = coverage.table()
    live = {row["watch_id"]: row["stored"] for row in rows}
    mismatch = [{"watch_id": w, "snapshot": snap.get(w), "coverage": live.get(w)} for w in sorted(set(snap) | set(live)) if snap.get(w) != live.get(w)]
    say({"watches": len(live), "mismatch": mismatch, "equal": not mismatch})
    return 1 if mismatch else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="家底页每日快照（经 scripts/fabric.sh run）")
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--no-official", action="store_true", help="不对官方接口数站上总数")
    sub.add_parser("show")
    sub.add_parser("check")
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        return run_snapshot(official=not args.no_official)
    return run_show() if args.command == "show" else run_check()


if __name__ == "__main__":
    sys.exit(main())
