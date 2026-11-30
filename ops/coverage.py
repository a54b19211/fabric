"""按入口对账：每个定时计划一行，站上多少、库里多少、差多少（M35-R4、R5）。只读、现算、不落表，不写库。

怎么跑（仓库根目录，经 scripts/fabric.sh，不给 FABRIC_DB 就连正式库，只读）：
  scripts/fabric.sh run ops/coverage.py               每个计划一行 JSON，最后一行汇总
  scripts/fabric.sh run ops/coverage.py --official    total_from 是 api 的入口再各发一个官方接口请求取现数（对外请求，
                                                      ClinicalTrials.gov、openFDA 各一次）；不带时这些入口 site_total 为空
  scripts/fabric.sh run ops/coverage.py --lint        只查清单（fetch/plates.json）和计划（fetch/catalog.py · WATCHES）对不对得上
每行 {"watch_id","tier","state","site_total","stored","dup_rows","skipped","unread","gap","bottom_reached_at",
  "last_success_at","verdict"}，算法和字段含义见 fetch/coverage.py（接口 GET /api/fabric/collection/coverage 用同一份）。
最后一行 {"plates": 清单版本号, "watches": n, "by_verdict": {...}, "must_ok": k, "must_total": m}。
--watch <计划> --by-group  分组读取的来源（hkex、hkex-reports，M48、M50 起还有 sec-8k、sec-filings、cninfo）每家公司一行
  {code, name, site_total, stored, skipped, unread, gap}（只读、不发请求；站上数取最近一个读到底的周期的回执），最后一行汇总
  {watch_id, list_version, companies, complete, gap_nonzero, site_total, stored, skipped, unread, bottom_reached_at, verdict}（没有 code 键）。
  全部公司 gap 为 0 且读到过底 verdict 才是 ok。计划不存在或不是分组读取的：{"error": ...}，退出码 2。
--lint 只打印一行 {"watches","in_plates","missing","extra","tiers","open","scheduled"}，对不上退出码 1。输出都是每行一个 JSON。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def say(data) -> None:
    print(json.dumps(data, ensure_ascii=False), flush=True)


def run_lint() -> int:
    from fetch import plates

    result = plates.lint()
    say(result)
    return 1 if result["missing"] or result["extra"] or result["watches"] != result["in_plates"] else 0


def run_table(official: bool) -> int:
    from fetch.coverage import table

    rows, total = table(official)
    for row in rows:
        say(row)
    say(total)
    return 0


def run_by_group(watch_id: str) -> int:
    from fetch import group_counts

    try:
        rows, total = group_counts.table(watch_id)
    except LookupError as exc:
        say({"error": str(exc), "watch_id": watch_id})
        return 2
    for row in rows:
        say(row)
    say(total)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按入口对账（只读；经 scripts/fabric.sh run）")
    parser.add_argument("--official", action="store_true", help="total_from 是 api 的入口现调官方接口数一次（对外请求）")
    parser.add_argument("--lint", action="store_true", help="只查清单和计划对不对得上")
    parser.add_argument("--watch", help="计划 id，和 --by-group 一起用")
    parser.add_argument("--by-group", action="store_true", help="分组读取的来源按公司一行对账（只读、不发请求）")
    args = parser.parse_args(argv)
    if args.by_group:
        if not args.watch:
            say({"error": "watch_required"})
            return 2
        return run_by_group(args.watch)
    return run_lint() if args.lint else run_table(args.official)


if __name__ == "__main__":
    sys.exit(main())
