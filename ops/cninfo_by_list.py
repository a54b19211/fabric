"""巨潮按名单补采（12-02）：给一份公司名单，把这些公司 2024-01-01 起的全部公告读到底；先补重点企业，再分批扩到全量医药股。

  FABRIC_DB=fabric scripts/fabric.sh run ops/cninfo_by_list.py <名单文件> --plan            只看：认出了哪些公司、库里已有多少，不发请求
  FABRIC_DB=fabric scripts/fabric.sh run ops/cninfo_by_list.py <名单文件>                   读（只在北京 22:00–次日 07:00）
  FABRIC_DB=fabric scripts/fabric.sh run ops/cninfo_by_list.py <名单文件> --batch-size 30 --batch 2   全量名单分批：第 2 批（第 31–60 家）

每晚自动跑：用户级定时器 datafabric-cninfo-bylist.timer（北京 22:10）起 ops/cninfo_by_list_nightly.sh，名单文件由服务的
  环境变量 CNINFO_BY_LIST_FILE 给（单元文件 ops/systemd/datafabric-cninfo-bylist.service；名单不在就打一行"等名单"退出）。
  一段读满会跨过 07:00 的就不再起这一段，07:00 以前停下。
手动跑（总账 ops/ledger.py 按这两个位置看"今晚名单补采有没有跑"）：名单放 /data/reference/cninfo-lists/<名字>.txt，
  输出写 /data/tmp/cninfo-by-list/run-<北京日期>.log，例如
  FABRIC_DB=fabric scripts/fabric.sh run ops/cninfo_by_list.py /data/reference/cninfo-lists/key30.txt > /data/tmp/cninfo-by-list/run-20261203.log 2>&1
名单文件：一行一家，写 6 位股票代码（后面可以跟名称，用空白、逗号或制表符隔开），或者只写公司名称；# 开头的行不算。
  只写名称的，按 Atlas 上市药企名单（本机只读接口，全称或简称）和采集用的上市药企清单（fetch/listed.py 读的那份）里的整名认；
  认不出的列在 --plan 里，不猜，读的时候跳过。
  代码 60、68 开头是上交所，00、30 开头是深交所；北交所（8、4、92 开头）巨潮这条读法不支持，列出来不读。
读法和存法同巨潮回填（fetch/sites/cninfo.py，一家公司一组、标题预筛、PDF 作附件）：一段最多 100 条，上一段的续读位置交给下一段；
  每段的任务键带名单的指纹，换一份名单不会取回别的名单的结果；中断了（或天亮了到 07:00）再跑同一条命令，从记下的位置接着读。
  库里这家已存的条数不少于上次读到的站上条数（fabric_runs 回执 group_counts）的，算读完了，跳过不重读（重读会把 PDF 再下一遍）；
  --include-done 也读它们。
一个站一个读者：开头看巨潮有没有别的读取在跑（fabric_runs 里 cninfo 有 running 的、10 分钟内建的），有就不读。
最后一行 {"companies", "read", "skipped_done", "unresolved", "new", "same", "unread", "stopped"}。退出码：读完 0，
  时段外或有别的读者 3，名单有问题 2，中途失败 1。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SOURCE = "cninfo"
WORK_DIR = Path("/data/tmp/cninfo-by-list")
CODE = re.compile(r"^\d{6}$")


def say(data) -> None:
    print(json.dumps(data, ensure_ascii=False), flush=True)


def exchange_of(code: str) -> str | None:
    if code.startswith(("60", "68")):
        return "SSE"
    if code.startswith(("00", "30")):
        return "SZSE"
    return None  # 北交所等：巨潮这条读法不支持


def read_names(path: Path) -> list[tuple[str, str]]:
    """名单文件 → [(代码或空, 名称或空)]，按文件里的顺序，同一代码只留第一次。"""
    rows, seen = [], set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"[\s,，\t]+", line) if p]
        code = next((p for p in parts if CODE.match(p)), "")
        name = " ".join(p for p in parts if p != code)
        key = code or name
        if key in seen:
            continue
        seen.add(key)
        rows.append((code, name))
    return rows


ATLAS_LISTED = "http://127.0.0.1:8100/api/objects/listed-pharma"  # Atlas 上市药企名单的只读接口（本机，同 ops/sync_listed.py）


def atlas_orgs() -> list[dict]:
    """Atlas 上市药企名单里沪深的公司（人写的名单，带全称、简称、代码、巨潮机构编号）；读不到是空。"""
    import urllib.request

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 本机接口，不走代理
        with opener.open(ATLAS_LISTED, timeout=20) as response:
            orgs = json.loads(response.read().decode("utf-8")).get("orgs") or []
    except Exception:  # noqa: BLE001 -- 读不到就只用采集清单认名称
        return []
    return [o for o in orgs if o.get("exchange") in ("SSE", "SZSE") and o.get("code")]


def known_names() -> dict[str, dict]:
    """名称 → 一行 {code, name_cn, exchange, cninfo_org_id?}：采集用的上市药企清单巨潮一段，加 Atlas 名单的全称和简称。只认整名。"""
    from fetch import listed

    table = {}
    for org in atlas_orgs():
        row = {"code": str(org["code"]), "name_cn": (org.get("aliases") or [org.get("name_cn")])[0], "exchange": org["exchange"],
               **({"cninfo_org_id": org["cninfo_org_id"]} if org.get("cninfo_org_id") else {})}
        for name in [org.get("name_cn"), *(org.get("aliases") or [])]:
            if name:
                table[str(name)] = row
    for row in (listed.load() or {}).get("cninfo") or []:
        for name in (row.get("name_cn"), row.get("name")):
            if name:
                table[str(name)] = row
    return table


def resolve(rows: list[tuple[str, str]]) -> tuple[list[dict], list[dict]]:
    """[(代码, 名称)] → (认出的公司 [{code, name_cn, exchange}], 认不出或不支持的 [{line, reason}])。"""
    names = known_names()
    companies, unresolved = [], []
    for code, name in rows:
        if not code:
            row = names.get(name)
            if not row:
                unresolved.append({"line": name, "reason": "名称在现行上市药企清单里找不到，请写股票代码"})
                continue
            code = str(row["code"])
            name = name or row.get("name_cn") or ""
        exchange = exchange_of(code)
        if not exchange:
            unresolved.append({"line": f"{code} {name}".strip(), "reason": "不是沪深 A 股代码（北交所等巨潮这条读法不支持）"})
            continue
        org_id = next((r.get("cninfo_org_id") for r in names.values() if str(r.get("code")) == code and r.get("cninfo_org_id")), None)
        companies.append({"code": code, "name_cn": name, "exchange": exchange, **({"cninfo_org_id": org_id} if org_id else {})})
    return companies, unresolved


def stored_and_totals(codes: list[str]) -> dict[str, dict]:
    """每家：库里已存的公告条数（不含附件）、最近一次读到的站上条数（fabric_runs 回执的 group_counts）。只读。"""
    from sqlalchemy import text

    from store import records

    found = {code: {"stored": 0, "site_total": None} for code in codes}
    with records.fabric_engine().connect() as conn:
        for code, count in conn.execute(text(
                "SELECT payload->'facts'->'extra'->>'stock_code', count(*) FROM fabric_versions "
                "WHERE source_id = :s AND replaced_by IS NULL AND payload->'facts'->>'role' = 'site_record' "
                "AND payload->'facts'->'extra'->>'stock_code' = ANY(:c) GROUP BY 1"), {"s": SOURCE, "c": codes}):
            found[code]["stored"] = int(count)
        for code, total in conn.execute(text(
                "SELECT DISTINCT ON (g->>'key') g->>'key', (g->>'site_total')::int FROM fabric_runs r "
                "CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(r.coverage->'group_counts') = 'array' "
                "THEN r.coverage->'group_counts' ELSE '[]'::jsonb END) g "
                "WHERE r.source_id = :s AND g->>'key' = ANY(:c) AND g->>'site_total' IS NOT NULL "
                "ORDER BY g->>'key', r.created_at DESC"), {"s": SOURCE, "c": codes}):
            found[code]["site_total"] = total
    return found


def other_reader() -> bool:
    """巨潮有没有别的读取在跑（10 分钟内建的、还是 running 的运行）。"""
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().connect() as conn:
        return bool(conn.execute(text(
            "SELECT 1 FROM fabric_runs WHERE source_id = :s AND state = 'running' "
            "AND created_at > clock_timestamp() - interval '10 minutes' LIMIT 1"), {"s": SOURCE}).first())


def pick(companies: list[dict], size: int, batch: int) -> list[dict]:
    """分批：第 batch 批（1 起），每批 size 家；size 是 0 就是全部。"""
    if not size:
        return companies
    return companies[(batch - 1) * size: batch * size]


def plan_rows(companies: list[dict], counts: dict[str, dict], include_done: bool) -> tuple[list[dict], list[dict]]:
    """(要读的, 读完了跳过的)：已存条数不少于上次读到的站上条数算读完了。"""
    todo, done = [], []
    for company in companies:
        got = counts.get(company["code"], {})
        finished = got.get("site_total") is not None and got.get("stored", 0) >= got["site_total"]
        (done if finished and not include_done else todo).append({**company, **got})
    return todo, done


def list_file(todo: list[dict]) -> tuple[Path, str]:
    """把要读的公司写成采集器认的清单文件（格式同 fetch/sites/listed_companies.json 的巨潮一段），返回 (路径, 指纹)。"""
    body = {"cninfo": [{k: c[k] for k in ("code", "name_cn", "exchange", "cninfo_org_id") if c.get(k)} for c in todo]}
    digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    path = WORK_DIR / f"list-{digest}.json"
    path.write_text(json.dumps({"version": f"by-list.{digest}", **body}, ensure_ascii=False, indent=1), encoding="utf-8")
    return path, digest


def window_open(moment=None) -> bool:
    from ops import recollect

    return recollect.window_open(SOURCE, moment or datetime.now(timezone.utc))


def leg_fits(moment, deadline: int) -> bool:
    """这一段起得了吗：现在在时段里，而且一段读满（deadline 秒，再留 60 秒收尾）时还在时段里——07:00 以前停下，不跨过去。"""
    return window_open(moment) and window_open(moment + timedelta(seconds=deadline + 60))


def run_legs(digest: str, deadline: int) -> dict:
    """一段接一段读到底；到 07:00 停（下次同一条命令接着读）。返回累计。"""
    from ops.backfill_source import read_leg, why_stop

    total = {"new": 0, "same": 0, "unread": 0, "stopped": None}
    continuation, leg = None, 1
    while True:
        if not leg_fits(datetime.now(timezone.utc), deadline):
            total["stopped"] = "outside_window"
            return total
        run = read_leg(SOURCE, "records", continuation, leg, deadline, f"bylist-{digest}")
        cover = run.coverage or {}
        message = run.error.get("message") if isinstance(run.error, dict) else run.error
        new, same, unread = cover.get("new_version_count", 0), cover.get("same_version_count", 0), len(cover.get("unread_items", []))
        total["new"], total["same"], total["unread"] = total["new"] + new, total["same"] + same, total["unread"] + unread
        say({"leg": leg, "state": run.state, "new": new, "same": same, "unread": unread, "stop_reason": cover.get("stop_reason"),
             "group": json.loads((cover.get("next_continuation") or {}).get("cursor") or "{}").get("g"), "error": message})
        if isinstance(run.error, dict) and run.error.get("code") == "site_refused":
            total["stopped"] = "site_refused"
            return total
        stop, finished = why_stop(run, cover, message, continuation, new + same == 0)
        if stop is None:
            continuation, leg = cover.get("next_continuation"), leg + 1
            continue
        total["stopped"] = None if finished else stop
        return total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="巨潮按名单补采（经 scripts/fabric.sh run，会写库）")
    parser.add_argument("names", type=Path, help="名单文件：一行一家，股票代码或名称")
    parser.add_argument("--plan", action="store_true", help="只看认出了哪些公司、库里已有多少，不发请求、不写库")
    parser.add_argument("--batch-size", type=int, default=0, help="分批：每批几家（默认 0 = 名单里的全部）")
    parser.add_argument("--batch", type=int, default=1, help="分批：读第几批（1 起）")
    parser.add_argument("--include-done", action="store_true", help="已读完的公司也重读（会把 PDF 再下一遍）")
    parser.add_argument("--deadline", type=int, default=120, help="每段最多几秒（5 到 120）")
    args = parser.parse_args(argv)
    if os.environ.get("FABRIC_DB") not in ("fabric", "fabric_check"):
        say({"error": "FABRIC_DB_required"})
        return 2
    companies, unresolved = resolve(read_names(args.names))
    chosen = pick(companies, args.batch_size, args.batch)
    try:
        counts = stored_and_totals([c["code"] for c in chosen])
    except Exception as exc:  # noqa: BLE001 -- 只打印异常类名，不带连接串
        say({"error": "db_error", "type": type(exc).__name__})
        return 1
    todo, done = plan_rows(chosen, counts, args.include_done)
    summary = {"companies": len(chosen), "read": len(todo), "skipped_done": len(done), "unresolved": unresolved}
    if args.plan:
        for row in todo:
            say({"plan": "read", **row})
        for row in done:
            say({"plan": "done", **row})
        say({**summary, "window_open_now": window_open()})
        return 0
    if not todo:
        say({**summary, "new": 0, "same": 0, "unread": 0, "stopped": None})
        return 0
    if not window_open():
        say({**summary, "error": "outside_window", "detail": "巨潮只在北京 22:00–次日 07:00 读"})
        return 3
    if other_reader():
        say({**summary, "error": "other_reader", "detail": "巨潮有别的读取在跑，一个站一个读者"})
        return 3
    path, digest = list_file(todo)
    os.environ["DATAFABRIC_LISTED_COMPANIES"] = str(path)  # 只在本进程：采集器这一次读这份名单
    os.environ["DATAFABRIC_FETCH_ENABLED"] = "true"
    try:
        total = run_legs(digest, args.deadline)
    except Exception as exc:  # noqa: BLE001 -- 只打印异常类名
        say({**summary, "error": "failed", "type": type(exc).__name__})
        return 1
    say({**summary, "list_file": str(path), **total})
    if total["stopped"] in ("outside_window",):
        return 3
    return 0 if total["stopped"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
