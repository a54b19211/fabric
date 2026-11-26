"""读一段：从来源列表的第几条起读几条，写进隔离库，打印这一段的回执。排障和验收用，不是回填命令。

干什么：验证"续读从记下的位置直接接着读"（M36）——给一个列表来源，从第 --at 条起读一段（最多 --records 条），
  看这一段发了几个请求、读到几条；--legs K 连着读 K 段，后一段用前一段给的续读位置。只读指定的几条，不一路读到底。
  读和存版本走现有的读取入口（read_public、fetch_job 的写库路径），内联执行的方式和 ops/recollect.py 同一个函数（inline_job），
  不经队列和采集工人，也不动任何服务的配置。
怎么跑（仓库根目录，一定经 scripts/fabric.sh；这个命令会写库，库名要显式给）：
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/read_leg.py cde_zdyz --query <列表入口网址> --at 600 --records 3
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/read_leg.py fda_api_enforcement --legs 3 --records 100
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/read_leg.py nmpa --ids <详情页网址> [<详情页网址> ...]
参数：
  来源           fetch/catalog.py 里已接通的来源编号。
  --query        读取入口：列表网页站点的列表入口网址（不给就是站点配置里的第一个）；接口站点不用给。
  --at N         从列表的第 N 条起读（从 0 数）。换算成"第几页、页内第几条"：N 除以站点配置里的每页条数（page_size）；
                 openFDA 接口用 skip=N（接口的 skip 上限是 25000）。续读从那一页的开头读起，所以实际第一条可能比 N 早一页以内。
                 站点配置没有 page_size 的列表站点不能用 --at。
  --records N    每段最多读几条，1 到 100，默认 3（版本数，页面和附件都算）。
  --legs K       连着读 K 段（默认 1 段）；后一段用前一段给的续读位置，前一段读到底了就提前结束。
  --ids          按记录号读（只对目录里写了支持按编号读的来源，网页站点按详情页网址）；不支持的来源报错退出。
必须显式给 FABRIC_DB（fabric 或 fabric_check，并且就是 DATAFABRIC_DATABASE_URL 指向的库），否则最后一行
  {"error": "FABRIC_DB_required"}、退出码 2，什么库都没碰（和 ops/recollect.py 同一个检查）。
每段打印一行 {"state", "error", "coverage"}：state 是这一段运行的状态（completed、partial、failed）；coverage 是这一段运行的回执，
  里面有 adopted_count（这一段读到并存了版本的条数，没变的也算）、new_version_count（其中新增的）、list_requests（为走到续读位置和翻页
  发的列表或接口请求数）、requests（全部请求数）、http_status、source_total、rows_listed、next_continuation 等。
带 --legs 时最后再打一行 {"legs": 读了几段, "requests": [各段请求数], "adopted": 各段 adopted_count 之和}。
退出码：每段都没有错误为 0，否则 1；参数不对 2。
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops.recollect import db_refusal, inline_job, say  # noqa: E402  recollect 的检查和内联执行，不复制一份

LEG_SECONDS = 120  # 每段最多用几秒（和定时计划一样；读满条数会更早停）
OPENFDA_SKIP_MAX = 25000


def fail(code: str, message: str = "") -> int:
    say({"error": code, **({"message": message} if message else {})})
    return 2


class AtUnsupported(ValueError):
    """来源的站点配置没有 page_size：--at 换算不了，不猜，改用 --page。"""


def start_continuation(source: str, query: str, at: int | None = None, page: int | None = None) -> dict | None:
    """从第 at 条（--at）或第 page 页（--page，从 1 数）起的续读位置（新格式，见 fetch/site_crawler.py）：网页站点 --page 是
    第 page-1 页（从 0 数）的页首，不用 page_size；--at 是第 at // page_size 页、页内第 at % page_size 条，来源没有 page_size 就
    抛 AtUnsupported。openFDA 接口是带 skip 的接口地址（--page P 的 skip 是 (P-1)×100）。什么都没给（或 --at 0）不用续读位置。"""
    from fetch.extractors.fda._openfda_base import OPENFDA_BASE, PAGE_SIZE, _page_url
    from fetch.site_profiles import SITE_PROFILES

    if page is None and not at:
        return None
    profile = SITE_PROFILES.get(source, {})
    if profile.get("api_resume") == "link":
        at = at if page is None else (page - 1) * PAGE_SIZE
        if at > OPENFDA_SKIP_MAX:
            raise ValueError(f"openFDA 的 skip 上限是 {OPENFDA_SKIP_MAX}，--at 不能更大")
        api = profile["api"]
        params = {"limit": PAGE_SIZE, "sort": api["sort"], "skip": at, **({"search": api["search"]} if api.get("search") else {})}
        return {"i": at, "a": 0, "p": 0, "nx": _page_url(OPENFDA_BASE + api["endpoint"], params), "row": 0}
    size = profile.get("page_size")
    if page is not None:  # 从第 page 页的页首读起：不用 page_size
        return {"i": (page - 1) * (size or 0), "a": 0, "p": 0, "page": page - 1, "row": 0}
    if not size:
        raise AtUnsupported(f"来源 {source} 的站点配置没有 page_size（每页条数），不能用 --at 换算成第几页；改用 --page <第几页>")
    return {"i": at, "a": 0, "p": 0, "page": at // size, "row": at % size}


def build_request(args):
    """命令行 → 这一段的采集请求（FetchRequest）。"""
    from fetch.catalog import sample_query, spec
    from fetch.site_profiles import SITE_PROFILES
    from store.record_models import FetchContinuation, FetchRequest

    plugin = spec(args.source).plugin
    if args.ids:
        by_url = plugin == "site_crawler" and SITE_PROFILES[args.source].get("source_type") != "api"  # 网页站点按详情页网址重抓
        if not by_url and (plugin == "site_crawler" or "ids" not in spec(args.source).read_modes):
            raise ValueError(f"来源 {args.source} 不支持按记录号读")
        query = "by_url" if plugin == "site_crawler" else (args.query or sample_query(args.source)[0])
    else:
        query = args.query or sample_query(args.source)[0]
    cursor = start_continuation(args.source, query, args.at, args.page) if not args.ids else None
    continuation = FetchContinuation(cursor=json.dumps(cursor), read_count=cursor["i"]) if cursor else None
    return FetchRequest(source_id=args.source, query=query, max_records=args.records, deadline_seconds=LEG_SECONDS,
                        source_record_ids=args.ids or [], continuation=continuation)


def read_one_leg(request) -> dict:
    """读一段并存版本（隔离库），返回 {state, error, coverage}。"""
    from store import records

    run, _ = records.create_fetch(request, key=f"read_leg:{request.source_id}:{time.time_ns()}")
    done = inline_job(run)
    return {"state": done.state, "error": done.error, "coverage": done.coverage}


def position(coverage: dict) -> list | None:
    """这一段读完后停在哪：[第几页, 页内已读完几条]，页从 1 数（和 --page 一致）。页内已读完几条是锚在页内的序号（从 1 数）；
    读完一页最后一条后停下，记的是这一页的 [页, 这一页的条数]，下一段从下一页的第 1 条起，所以各段严格靠后。
    openFDA 按每页 100 条算；读到底了没有续读位置的是 None。"""
    after = (coverage or {}).get("next_continuation")
    if not after:
        return None
    cursor = json.loads(after["cursor"])
    if "page" in cursor:
        return [cursor["page"] + 1, cursor.get("row", 0)]
    if "nx" in cursor:
        from fetch.extractors.fda._openfda_base import PAGE_SIZE

        return [cursor["i"] // PAGE_SIZE + 1, cursor["i"] % PAGE_SIZE]
    return None


def summary(results: list) -> dict:
    """--legs 最后一行：读了几段、各段的请求数和列表请求数、各段读完后停在哪、新读到的合计；出错（如卡住 no_progress）带 error。"""
    error = next((r["error"]["code"] for r in results if isinstance(r["error"], dict) and r["error"].get("code")), None)
    covers = [r["coverage"] or {} for r in results]
    return {"legs": len(results), "requests": [c.get("requests", 0) for c in covers],
            "list_requests": [c.get("list_requests", 0) for c in covers], "positions": [position(c) for c in covers],
            "adopted": sum(c.get("adopted_count", 0) for c in covers), **({"error": error} if error else {})}


def parse(argv):
    parser = argparse.ArgumentParser(description="从列表第几条起读一段，写进隔离库（经 scripts/fabric.sh run，FABRIC_DB 必须显式给）")
    parser.add_argument("source", help="来源编号，如 cde_zdyz、nmpa、fda_api_enforcement")
    parser.add_argument("--query", help="读取入口：列表网页站点的列表入口网址")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--page", type=int, help="从列表第几页的页首读起（从 1 数，页面上显示的第几页）")
    where.add_argument("--at", type=int, help="从列表的第几条起读（从 0 数；要站点配置里有 page_size，没有的来源改用 --page）")
    parser.add_argument("--records", type=int, default=3, help="每段最多读几条（1 到 100，默认 3）")
    parser.add_argument("--legs", type=int, help="连着读几段")
    parser.add_argument("--ids", nargs="+", help="按记录号读")
    return parser.parse_args(argv)


def preflight_bad(source: str) -> list:
    """这个来源的定时计划里，进程环境走直连还是代理和期望不符的（国内站点必须直连，和 ops/recollect.py 同一个检查）。"""
    from fetch.catalog import WATCHES
    from ops.preflight import check_watches

    watch_ids = {watch["id"] for watch in WATCHES if watch["request"]["source_id"] == source}
    return [row for row in check_watches() if not row["ok"] and row["watch_id"] in watch_ids]


def run_legs(request, legs: int) -> list:
    """连着读 legs 段，后一段用前一段给的续读位置；一段出错、或来源没有下一段了就提前结束。每段打印一行。"""
    from store.record_models import FetchContinuation

    results = []
    for _ in range(legs):
        result = read_one_leg(request)
        say(result)
        results.append(result)
        after = (result["coverage"] or {}).get("next_continuation")
        if result["error"] or not after:
            break
        request = request.model_copy(update={"continuation": FetchContinuation(**after)})
    return results


def main(argv=None) -> int:
    refusal = db_refusal(os.environ)
    if refusal:  # 还没导入任何业务模块、没连库、没发请求
        say(refusal)
        return 2
    args = parse(argv)
    if (args.at or 0) < 0 or (args.page is not None and args.page < 1) or not 1 <= args.records <= 100 or (
            args.legs is not None and args.legs < 1):
        return fail("invalid_arguments", "--at 不能是负数，--page 从 1 数，--records 要在 1 到 100 之间，--legs 至少 1")
    from fetch.catalog import FETCHABLE

    if args.source not in FETCHABLE:
        return fail("unknown_source", args.source)
    bad = preflight_bad(args.source)
    if bad:  # 不符就不发请求
        for row in bad:
            say(row)
        return fail("preflight_failed")
    try:
        request = build_request(args)
    except AtUnsupported as exc:
        return fail("at_unsupported", str(exc))
    except ValueError as exc:
        return fail("invalid_arguments", str(exc))

    os.environ["DATAFABRIC_FETCH_ENABLED"] = "true"  # 只在本进程：服务的环境不动
    results = run_legs(request, args.legs or 1)
    if args.legs:
        say(summary(results))
    return 0 if all(r["error"] is None for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
