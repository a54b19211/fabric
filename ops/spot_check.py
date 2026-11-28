"""抽样回原网页核（M43-R4）：从库里这个入口的现行页面记录里随机取 n 篇，重新打开原网页，比四样：标题、发布日期、附件个数、正文字数。
只读：不存库、不下载附件。核的是"库里存的和站上现在的是不是同一篇、存的时候有没有走样"；提取规则对不对不在这里重核。

怎么跑（仓库根目录，一定经 scripts/fabric.sh；只读命令，不给 FABRIC_DB 时连正式库，自测时写 FABRIC_DB=fabric_check）：
  scripts/fabric.sh run ops/spot_check.py nmpa-fxjzh --n 5
随机种子取今天的日期（YYYY-MM-DD）：同一天重跑，库没变，抽到同样的篇。
网页只用采集现成的 _Reader.open_page 打开和解析（取页面、解析、拼多页文章的子页、站点收尾），附件只数页面上登记了几个
（和库里这条记录的 facts.attachment_record_ids 的个数比），不下载。
每篇一行 {"url","title","date","attachments","length","ok","stored","fresh"}：前四个是各自一致不一致（真假），ok 是四样都一致；
stored、fresh 是库里存的和站上现在的四个原值。正文字数差不超过库里字数的 2% 算一致。
最后一行 {"watch_id","checked","ok","http_status"}：核了几篇、其中 ok 几篇、这次命令发出的页面请求的状态码计数（G15）。
遇到 412、403：马上停，不再取后面的，最后一行多 "error": "blocked" 和状态码、网址，退出码 4（报项目经理，不换读法）。
别的取页失败（超时、404）：这一篇 ok 为假，行里带 error，接着下一篇。
退出码：全部 ok 为 0，有不一致 1，参数不对、计划不认识 2，被拦 4。
"""

import argparse
import json
import os
import random
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops.recollect import db_refusal, say  # noqa: E402  FABRIC_DB 的检查和打印，不复制一份

TOLERANCE = 0.02  # 正文字数允许的差：库里字数的 2%
BLOCKED = ("412", "403")
CANDIDATE_LIMIT = 20000
IDS_SQL = ("SELECT source_record_id FROM fabric_versions WHERE source_id = :s AND NOT is_demo AND replaced_by IS NULL "
           "AND position('#attachment' in source_record_id) = 0 "
           "AND COALESCE(payload->>'entry', payload->>'source_url') = :q ORDER BY source_record_id LIMIT :n")
ONE_SQL = ("SELECT payload->>'title', payload->'source_published_at'->>'value', "
           "COALESCE(jsonb_array_length(payload->'facts'->'attachment_record_ids'), 0), payload->>'raw_content' "
           "FROM fabric_versions WHERE source_id = :s AND NOT is_demo AND replaced_by IS NULL AND source_record_id = :u "
           "AND COALESCE(payload->>'entry', payload->>'source_url') = :q LIMIT 1")


def fail(code: str, exit_code: int = 2) -> int:
    say({"error": code})
    return exit_code


def pick(ids: list, n: int, today: str) -> list:
    """从候选里抽 n 篇：种子是日期，候选按记录号排好序，同一天同样的候选抽到同样的篇。"""
    return random.Random(today).sample(sorted(ids), min(n, len(ids)))


def length_ok(stored: int, fresh: int) -> bool:
    """正文字数：差不超过库里字数的 2%（库里是 0 的，站上也得是 0）。"""
    return abs(fresh - stored) <= stored * TOLERANCE


def stored_view(row) -> dict:
    """库里这一篇存的四样：标题、发布日期、附件个数（页面登记的）、正文字数（原件 parsed.markdown）。"""
    title, day, attachments, raw = row
    markdown = ((json.loads(raw) if raw else {}).get("parsed") or {}).get("markdown") or ""
    return {"title": (title or "").strip(), "date": day, "attachments": int(attachments or 0), "length": len(markdown)}


def fresh_view(parsed: dict) -> dict:
    """站上现在的四样，口径和存的时候一样：日期转成 source_published_at.value 的写法，附件是页面上登记的链接个数。"""
    from fetch.site_crawler import _links
    from store.record_models import source_time

    day = source_time(parsed.get("publish_date") or None, "site_publish_date")
    return {"title": (parsed.get("title") or "").strip(), "date": day.value if day else None,
            "attachments": len(_links(parsed)), "length": len(parsed.get("markdown") or "")}


def compare(url: str, stored: dict, fresh: dict) -> dict:
    same = {"title": stored["title"] == fresh["title"], "date": stored["date"] == fresh["date"],
            "attachments": stored["attachments"] == fresh["attachments"],
            "length": length_ok(stored["length"], fresh["length"])}
    return {"url": url, **same, "ok": all(same.values()), "stored": stored, "fresh": fresh}


def blocked_status(exc) -> str | None:
    """取页失败是被站点拦了（HTTP 412、403）就返回状态码。"""
    text = str(exc)
    return next((code for code in BLOCKED if text.startswith("HTTP " + code)), None)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="抽样回原网页核（只读；经 scripts/fabric.sh run）")
    parser.add_argument("watch_id")
    parser.add_argument("--n", type=int, default=5, help="抽几篇（默认 5）")
    args = parser.parse_args(argv)
    if os.environ.get("FABRIC_DB"):  # 只读命令：不给就连正式库；给了就得是对的
        refusal = db_refusal(os.environ)
        if refusal:
            say(refusal)
            return 2
    if args.n < 1:
        return fail("invalid_arguments")

    from fetch.catalog import WATCHES, spec
    from fetch.site_profiles import SITE_PROFILES

    watch = next((w for w in WATCHES if w["id"] == args.watch_id), None)
    if watch is None:
        return fail("unknown_watch")
    site, entry = watch["request"]["source_id"], watch["request"]["query"]
    if spec(site).plugin != "site_crawler" or SITE_PROFILES[site].get("source_type") in ("api", "table_page", "json_list"):
        return fail("not_a_web_watch")

    from ops.read_leg import preflight_bad

    bad = preflight_bad(site)
    if bad:  # 国内站点必须直连：不符就不发请求
        for row in bad:
            say(row)
        return fail("preflight_failed", 1)

    from sqlalchemy import text

    from fetch import transport
    from fetch.site_crawler import _fabric_reader, _Reader
    from store.record_models import FetchRequest

    engine = _fabric_reader()
    if engine is None:
        return fail("no_database")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout='10s'"))
        ids = [r[0] for r in conn.execute(text(IDS_SQL), {"s": site, "q": entry, "n": CANDIDATE_LIMIT})]
    chosen = pick(ids, args.n, date.today().isoformat())
    transport.reset_sent()
    checked = good = 0
    blocked = None
    for url in chosen:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL statement_timeout='10s'"))
            row = conn.execute(text(ONE_SQL), {"s": site, "u": url, "q": entry}).first()
        if row is None:
            continue
        stored = stored_view(row)
        reader = _Reader(FetchRequest(source_id=site, query="by_url", source_record_ids=[url], max_records=1))
        try:
            _, parsed, _ = reader.open_page(url)
        except Exception as exc:  # noqa: BLE001 -- 取页失败如实记
            code = blocked_status(exc)
            checked += 1
            say({"url": url, "title": False, "date": False, "attachments": False, "length": False, "ok": False,
                 "stored": stored, "error": str(exc)[:200]})
            if code:
                blocked = {"status": code, "url": url}
                break
            continue
        line = compare(url, stored, fresh_view(parsed))
        checked += 1
        good += line["ok"]
        say(line)
    last = {"watch_id": args.watch_id, "checked": checked, "ok": good, "http_status": dict(transport.SENT["status"])}
    if blocked:
        say({**last, "error": "blocked", **blocked})
        return 4
    if not checked:
        say({**last, "error": "no_records"})
        return 1
    say(last)
    return 0 if good == checked else 1


if __name__ == "__main__":
    sys.exit(main())
