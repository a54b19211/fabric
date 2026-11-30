"""按公司对账（M47-R3，M48、M50 共用）：分组读取的来源（港交所、SEC、巨潮）一家公司一行，站上多少、库里多少、差多少。
只读、现算、不落表、不发请求。

数从两处来：
  - 站上数：读的时候拉取函数给每家公司一个 GroupInfo（站上总数、被跳过的条数），读取方记进运行回执的 group_counts；
    这里取最近一个读到底的周期里各段回执，同一家后来的覆盖先前的（续读会把同一家再报一次）。
  - 库里数：fabric_versions 里这个来源的现行记录（不含附件），按 facts.extra 里的公司代码分组数。
读不到（unread）：回执 unread_items 里带 group 的，按公司和网址去重。读到底以后才修好的读不到不会自动消掉，要重跑回填。
gap = site_total − stored − 平账的几项（SUBTRACT，按来源登记；默认只减 skipped）。站上数为空（这家还没读到、请求失败）时 gap 为空。
"""

from __future__ import annotations

from sqlalchemy import text

from fetch import reconcile

# 库里按哪个 facts.extra 键分组
GROUP_FIELD = {"hkex": "stock_code", "hkex_reports": "stock_code", "sec_8k": "ticker", "sec_filings": "ticker",
               "cninfo": "stock_code"}
# 平账时从站上数里减去的几项；没登记的来源只减 skipped
SUBTRACT: dict[str, tuple[str, ...]] = {"sec_8k": ("unread",), "sec_filings": ("unread",)}
# "读不到"只算因为超过采集器大小上限（转成文字后超过 1 MiB）没存的；别的原因取不到的另记 fetch_failed，不平账（算缺口）。
# 港交所没有这个区分：整家公司请求失败时站上数就是空，缺口也是空
OVERSIZE_ONLY = frozenset({"sec_8k", "sec_filings", "cninfo"})
OVERSIZE_MARK = "1 MiB"
STATEMENT_TIMEOUT_MS = 15000


def subtract_for(source_id: str) -> tuple[str, ...]:
    return SUBTRACT.get(source_id, ("skipped",))


def companies_for(source_id: str) -> list[dict]:
    """名单里的公司 [{"code", "name"}]（和读取用的是同一份名单）。"""
    from fetch import listed

    if source_id in ("hkex", "hkex_reports"):
        return [{"code": row["code"], "name": row.get("name", "")} for row in listed.hkex_companies()]
    if source_id in ("sec_8k", "sec_filings"):
        return [{"code": row["ticker"], "name": ""} for row in listed.sec_companies()]
    if source_id == "cninfo":
        return [{"code": row["code"], "name": row.get("name_cn") or row.get("name", "")} for row in listed.cninfo_companies()]
    raise LookupError("not_a_group_watch")


def receipts(conn, source_id: str, query: str, until) -> tuple[dict, dict]:
    """最近一个读到底的周期（读到底那一段在 until 之前开始）的回执：({代码: group_counts 一项}, {代码: {读不到的网址: 原因}})。"""
    conn.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
    args = {"s": source_id, "q": query, "u": until}
    first = conn.execute(text(f"SELECT max(created_at) FROM fabric_runs WHERE {reconcile._SEGMENT} AND created_at <= :u "
                              "AND request_payload->>'continuation' IS NULL"), args).scalar()
    if first is None:
        return {}, {}
    found = conn.execute(text(f"SELECT coverage->'group_counts', coverage->'unread_items' FROM fabric_runs "
                              f"WHERE {reconcile._SEGMENT} AND created_at BETWEEN :f AND :u ORDER BY created_at, id"),
                         {**args, "f": first}).all()
    groups: dict[str, dict] = {}
    unread: dict[str, dict] = {}
    for counts, items in found:
        for info in counts or []:
            groups[str(info["key"])] = info
        for item in items or []:
            if item.get("group"):
                unread.setdefault(str(item["group"]), {})[item.get("url")] = item.get("reason") or ""
    return groups, unread


def stored_by_group(conn, source_id: str) -> dict[str, int]:
    """库里这个来源每家公司的现行记录数（不含附件）。"""
    conn.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
    rows = conn.execute(text(
        "SELECT payload->'facts'->'extra'->>CAST(:f AS text), count(*) FROM fabric_versions "
        "WHERE source_id = :s AND NOT is_demo AND replaced_by IS NULL AND position('#attachment' in source_record_id) = 0 "
        "GROUP BY 1"), {"f": GROUP_FIELD[source_id], "s": source_id}).all()
    return {str(key): int(count) for key, count in rows if key is not None}


def build_rows(source_id: str, companies: list[dict], groups: dict, unread: dict, stored: dict) -> list[dict]:
    """每家公司一行 {code, name, site_total, stored, skipped, unread, gap}（纯函数）。
    人民币柜台的公司：站上数 0，多一个 note 写明对应的港元柜台。"""
    rows = []
    taken = subtract_for(source_id)
    for company in companies:
        code = str(company["code"])
        info = groups.get(code)
        failed = unread.get(code) or {}
        oversize = sum(OVERSIZE_MARK in str(reason) for reason in failed.values())
        site_total = info.get("site_total") if info else None
        skipped = (info.get("skipped") or 0) if info else 0
        row = {"code": code, "name": company.get("name") or (info or {}).get("name") or "", "site_total": site_total,
               "stored": stored.get(code, 0), "skipped": skipped,
               "unread": oversize if source_id in OVERSIZE_ONLY else len(failed)}
        if source_id in OVERSIZE_ONLY:
            row["fetch_failed"] = len(failed) - oversize
        row["gap"] = None if site_total is None else site_total - row["stored"] - sum(row[name] for name in taken)
        extra = (info or {}).get("extra") or {}
        if extra.get("rmb_counter_of"):
            row["note"] = "rmb_counter_of " + str(extra["rmb_counter_of"])
        rows.append(row)
    return rows


def totals(rows: list[dict]) -> dict:
    """各家加起来：站上数只加有数的；gap_abs 是各家缺口的绝对值之和，没读到的家各算 1。"""
    known = [row for row in rows if row["site_total"] is not None]
    return {"site_total": sum(row["site_total"] for row in known), "stored": sum(row["stored"] for row in rows),
            "skipped": sum(row["skipped"] for row in rows), "unread": sum(row["unread"] for row in rows),
            "gap_abs": sum(abs(row["gap"]) for row in known) + (len(rows) - len(known)),
            "gap_nonzero": sum(row["gap"] != 0 for row in rows), "complete": sum(row["gap"] == 0 for row in rows)}


def table(watch_id: str) -> tuple[list[dict], dict]:
    """ops/coverage.py --watch <计划> --by-group：(每家一行, 汇总)。计划不存在抛 LookupError("unknown_watch")，
    不是分组读取的抛 LookupError("not_a_group_watch")。"""
    from fetch import coverage, listed, source_refresh
    from fetch.catalog import spec
    from store import records
    from store.timestamps import parse_timestamp

    watch = next((w for w in source_refresh.catalog_watches() if w.id == watch_id), None)
    if watch is None:
        raise LookupError("unknown_watch")
    source = watch.request.source_id
    if not spec(source).incremental.by_group or source not in GROUP_FIELD:
        raise LookupError("not_a_group_watch")
    companies = companies_for(source)
    with records.fabric_engine().begin() as conn:
        state = coverage._states(conn, [watch]).get(watch_id, {})
        bottom = state.get("bottom_reached_at")
        groups, unread = receipts(conn, source, watch.request.query, parse_timestamp(bottom)) if bottom else ({}, {})
        stored = stored_by_group(conn, source)
    rows = build_rows(source, companies, groups, unread, stored)
    return rows, summary(watch_id, rows, bottom, listed.version())


def summary(watch_id: str, rows: list[dict], bottom, list_version: str) -> dict:
    """汇总行（没有 code 键，验收脚本靠它挑公司行）：读到过底、每家 gap 都是 0 → ok；一条都没读 → not_read；其余 short。"""
    total = totals(rows)
    if all(row["site_total"] is None for row in rows) and total["stored"] == 0:
        verdict = "not_read"
    elif bottom and rows and total["gap_nonzero"] == 0:
        verdict = "ok"
    else:
        verdict = "short"
    return {"watch_id": watch_id, "list_version": list_version, "companies": len(rows), "complete": total["complete"],
            "gap_nonzero": total["gap_nonzero"], "site_total": total["site_total"], "stored": total["stored"],
            "skipped": total["skipped"], "unread": total["unread"], "bottom_reached_at": bottom, "verdict": verdict}
