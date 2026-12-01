"""按入口对账表（M35-R4）：每个定时计划一行，站上多少、库里多少、差多少。只读、现算、不落表。
ops/coverage.py（命令行）和 GET /api/fabric/collection/coverage 都调这里的 table()，没有第二份算法。

一行 {watch_id, tier, state, site_total, stored, dup_rows, skipped, unread, gap, reread_rows, attachment_timeouts, pager_overlaps,
  bottom_reached_at, last_success_at, verdict}（后三个数只看不算，不进 gap；M39-R11）：
  site_total  total_from 是 site：计划状态里记的站上总数（state.source_total）；是 api：只有 official=True 时现调官方接口数一次，
              否则为空；是 pages：读到底时记下的 state.reconciled.rows_listed；none 或没有清单项：空。
  stored      库里这个入口的现行记录数，不含附件（fetch/reconcile.py · stored_counts）；pages 类入口取 state.reconciled.stored。
  dup_rows / skipped / unread
              最近一个读到底的周期里各段回执之和（fetch/reconcile.py · cycle_tally）；pages 类入口取 state.reconciled 里记的；
              还没有读到底的周期是空。
  gap         site_total − stored − dup_rows − skipped；site_total 为空时为空。读不到的（unread）不从里面减。
  verdict     off → failed → not_read → unknown → ok → short，先到先判（见 verdict()）。
"""

from __future__ import annotations

from loguru import logger

from fetch import deadlinks, plates, reconcile, source_refresh, sources, transport
from store import records
from store.record_models import FabricError
from store.timestamps import parse_timestamp

VERDICTS = ("off", "failed", "not_read", "unknown", "ok", "short")


def allowed_gap(tolerance, site_total) -> float:
    """tolerance 整数是条数，小数是站上总数的比例。"""
    return tolerance * site_total if isinstance(tolerance, float) else tolerance


def verdict(*, tier, state, stored, site_total, gap, bottom_reached_at, tolerance, overlap_unbalanced=False) -> str:
    """先后判：off（清单里是 off）→ failed（计划状态是 failed 或 blocked）→ not_read（库里一条没有、也没有计划状态）→
    unknown（site_total 为空）→ short（例外，M39-R11：这个周期有跨页再出现的行，站上总数又不等于存了的加跳过的加读不到的：翻页漏掉的条目
    补得回来，不许拿容差抵）→ ok（读到过底，且 gap 的绝对值不超过 tolerance）→ short（其余）。"""
    if tier == "off":
        return "off"
    if state.get("state") in ("failed", "blocked"):
        return "failed"
    if stored == 0 and not state:
        return "not_read"
    if site_total is None:
        return "unknown"
    if overlap_unbalanced:
        return "short"
    if bottom_reached_at and abs(gap) <= allowed_gap(tolerance, site_total):
        return "ok"
    return "short"


def with_dead_links(conn, watch, until, tally):
    """已核实的死链（fetch/deadlinks.py）还在本周期没读到里的，从没读到挪到跳过，并记 dead_links 条数；清单没有这个入口的条目、没有周期回执时原样返回。"""
    dead = deadlinks.urls(watch.id)
    if not tally or not dead:
        return tally
    moved = reconcile.cycle_dead(conn, watch.request.source_id, watch.request.query, until, dead)
    return {**tally, "skipped": tally["skipped"] + moved, "unread": tally["unread"] - moved, "dead_links": moved}


def build_row(watch_id, plate, state, live_stored, tally, official_total=None) -> dict:
    """一行对账。plate 是清单里这个计划的一项，state 是计划状态（没有是 {}），live_stored 是库里现行条数，
    tally 是最近一个读到底的周期的回执之和（没有是 None），official_total 是官方现数（没带 --official 是 None）。"""
    plate, state = plate or {}, state or {}
    total_from, reconciled = plate.get("total_from"), state.get("reconciled") or {}
    if total_from == "pages":  # 页面不报总数：只在读到底时对一次账，表里取那时记下的数
        site_total, stored, counts = reconciled.get("rows_listed"), reconciled.get("stored", live_stored), reconciled
    else:
        site_total = {"site": state.get("source_total"), "api": official_total}.get(total_from)
        stored, counts = live_stored, tally or {}
    site_total = site_total if isinstance(site_total, int) and not isinstance(site_total, bool) else None
    dup_rows, skipped = counts.get("dup_rows"), counts.get("skipped")
    gap = None if site_total is None else site_total - stored - (dup_rows or 0) - (skipped or 0)
    bottom = state.get("bottom_reached_at")
    extra = {name: (counts.get(name) or 0) if counts else None for name in ("reread_rows", "attachment_timeouts", "pager_overlaps")}
    # 翻页漏条目的例外（R11）：有跨页再出现的行，站上总数又对不上「存了的 + 跳过 + 读不到」
    unbalanced = bool(extra["pager_overlaps"]) and site_total is not None and site_total != stored + (skipped or 0) + (counts.get("unread") or 0)
    return {
        "watch_id": watch_id, "tier": plate.get("tier"), "state": state.get("state"), "site_total": site_total,
        "stored": stored, "dup_rows": dup_rows, "skipped": skipped, "unread": counts.get("unread"), "gap": gap,
        **extra, "dead_links": counts.get("dead_links") or 0, "bottom_reached_at": bottom, "last_success_at": state.get("last_success_at"),
        "verdict": verdict(tier=plate.get("tier"), state=state, stored=live_stored, site_total=site_total, gap=gap,
                           bottom_reached_at=bottom, tolerance=plate.get("tolerance"), overlap_unbalanced=unbalanced),
    }


def with_groups(conn, watch, plate, state, row) -> dict:
    """分组读取的来源（港交所、SEC、巨潮）total_from 是 site 的入口：站上数、跳过、读不到取各家之和，gap 取各家缺口绝对值之和，
    没读到的家各算 1；每家 gap 都是 0 且读到过底，入口才是 ok（M47-R3）。别的入口原样返回。"""
    from fetch import group_counts
    from fetch.catalog import spec

    source = watch.request.source_id
    if (plate or {}).get("total_from") != "site" or source not in group_counts.GROUP_FIELD or not spec(source).incremental.by_group:
        return row
    bottom = state.get("bottom_reached_at")
    groups, unread = group_counts.receipts(conn, source, watch.request.query, parse_timestamp(bottom)) if bottom else ({}, {})
    try:
        companies = group_counts.companies_for(source)
    except FabricError as exc:  # 巨潮没有名单就不读（没有退路）：这一行照原样（没读过），不让整张对账表打不出来
        if exc.code != "listed_missing":
            raise
        return row
    rows = group_counts.build_rows(source, companies, groups, unread, group_counts.stored_by_group(conn, source))
    total = group_counts.totals(rows)
    known = any(item["site_total"] is not None for item in rows)
    site_total, gap = (total["site_total"], total["gap_abs"]) if known else (None, None)
    row.update(site_total=site_total, skipped=total["skipped"], unread=total["unread"], dup_rows=0, gap=gap)
    row["verdict"] = verdict(tier=plate.get("tier"), state=state, stored=row["stored"], site_total=site_total, gap=gap,
                             bottom_reached_at=bottom, tolerance=0)
    return row


def summary(rows) -> dict:
    """最后一行：{"plates": 清单版本号, "watches", "by_verdict", "must_ok", "must_total"}。"""
    must = [row for row in rows if row["tier"] == "must"]
    return {"plates": plates.load()["version"], "watches": len(rows),
            "by_verdict": {name: sum(row["verdict"] == name for row in rows) for name in VERDICTS},
            "must_ok": sum(row["verdict"] == "ok" for row in must), "must_total": len(must)}


def official_total(watch) -> int | None:
    """官方接口现数一次（一个请求）：ClinicalTrials v2（countTotal=true、pageSize=1，检索词是计划的）、openFDA 的
    meta.results.total（CRL、药品召回）。请求的网址和参数复用读取时的构造（fetch/sources.py · _api_page、
    fetch/extractors/fda/_openfda_base.py）。别的来源没有官方数，是 None；请求出错也是 None（verdict 记 unknown）。"""
    source, request = watch.request.source_id, watch.request
    try:
        if source in ("clinicaltrials", "fda_crl"):
            url, params, _ = sources._api_page(request, None, 1, 0)
        elif source == "fda_api_enforcement":
            url, params = _enforcement_request()
        elif source in ("sec_8k", "sec_filings"):  # M48：名单里每家一个请求，各家这些表单 since 以后的份数相加
            from fetch.site_profiles import SITE_PROFILES
            from fetch.sites.sec_filings import official_site_total

            return official_site_total(SITE_PROFILES[source]["api"])
        else:
            return None
        response = transport.get(url, params, timeout=30)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        kind = "fda_crl" if source == "fda_api_enforcement" else source  # 同是 openFDA 的 meta.results.total
        return sources._api_total(kind, sources.parse_json(response.content.decode("utf-8")))
    except (Exception, transport.Stop) as exc:  # noqa: BLE001 -- 官方现数取不到（含 openFDA 今天的请求数用完）不让整张表出不来，这一行记 unknown
        logger.warning("官方现数取不到 {}：{}", watch.id, type(exc).__name__)
        return None


def _enforcement_request():
    from fetch.extractors.fda._openfda_base import OPENFDA_BASE
    from fetch.site_profiles import SITE_PROFILES

    api = SITE_PROFILES["fda_api_enforcement"]["api"]
    params = {"limit": 1, **({"search": api["search"]} if api.get("search") else {})}
    return OPENFDA_BASE + api["endpoint"], params


def _states(conn, watches) -> dict[str, dict]:
    from sqlalchemy import text

    keys = {source_refresh._key(watch): watch.id for watch in watches}
    rows = conn.execute(text("SELECT watch_key, state FROM fabric_source_watches WHERE watch_key = ANY(:k)"),
                        {"k": list(keys)})
    return {keys[key]: dict(state) for key, state in rows}


def table(official: bool = False) -> tuple[list[dict], dict]:
    """(每个计划一行, 最后一行汇总)。official=True 时对 total_from 是 api 的计划各发一个官方接口请求。"""
    watches, by_plate = source_refresh.catalog_watches(), plates.by_watch()
    given = {watch.id: official_total(watch) for watch in watches
             if official and by_plate.get(watch.id, {}).get("total_from") == "api"}
    with records.fabric_engine().begin() as conn:
        states = _states(conn, watches)
        stored = reconcile.stored_counts(conn, [(w.id, w.request.source_id, w.request.query) for w in watches])
        rows = []
        for watch in watches:
            state, bottom = states.get(watch.id, {}), states.get(watch.id, {}).get("bottom_reached_at")
            plate = by_plate.get(watch.id)
            counted = bottom and (plate or {}).get("total_from") != "pages"  # pages 类取 reconciled，不用现算
            tally = reconcile.cycle_tally(conn, watch.request.source_id, watch.request.query,
                                          parse_timestamp(bottom)) if counted else None
            tally = with_dead_links(conn, watch, parse_timestamp(bottom), tally) if counted else None
            rows.append(mark_shared(watch, with_groups(conn, watch, plate, state, build_row(watch.id, plate, state, stored[watch.id], tally, given.get(watch.id)))))
    return rows, summary(rows)


def mark_shared(watch, row: dict) -> dict:
    """专题合计来源的计划行标上 stored_basis：这一行的 stored 是整个来源的合计，各专题有重叠。"""
    if watch.request.source_id in reconcile.SHARED_TOPIC_SOURCES:
        row["stored_basis"] = reconcile.SOURCE_TOTAL_NOTE
    return row


def row_of(watch_id: str) -> dict:
    """一个计划的一行对账（和 table() 同一个算法，只算这一行；ops/recollect.py --fill 补漏前后用，M39-R12）。"""
    watch = next(w for w in source_refresh.catalog_watches() if w.id == watch_id)
    plate = plates.by_watch().get(watch_id)
    with records.fabric_engine().begin() as conn:
        state = _states(conn, [watch]).get(watch_id, {})
        stored = reconcile.stored_counts(conn, [(watch.id, watch.request.source_id, watch.request.query)])[watch_id]
        bottom = state.get("bottom_reached_at")
        counted = bottom and (plate or {}).get("total_from") != "pages"
        tally = reconcile.cycle_tally(conn, watch.request.source_id, watch.request.query, parse_timestamp(bottom)) if counted else None
        tally = with_dead_links(conn, watch, parse_timestamp(bottom), tally) if counted else None
        return mark_shared(watch, with_groups(conn, watch, plate, state, build_row(watch_id, plate, state, stored, tally)))
