"""家底页的每日快照（M55-R2）：每个入口一行加每个入口最新至多 20 条样例，写进 fabric_inventory_watch、fabric_inventory_sample（V061）。
页面只读这两张小表，不现查版本大表。命令是 ops/inventory.py，接口是 GET /api/fabric/collection/inventory。

数字不另数：条数 stored、站上总数 site_total、差 gap、状态 verdict、最近成功时间，全部抄 fetch/coverage.py · table() 的行（M35 对账）。
这里自己算的只有三样：
  1. 每个入口的最早、最晚日期（按日期规则，见 fetch/inventory_rules.json）；
  2. 最新 20 条样例（标题、日期、原文网址、正文开头 500 字、附件名）；
  3. 一条现行记录的键路径 record_keys（给 A6：只列 facts 里的键，加外层 source_url、first_seen_at、source_updated_at 三个）。
官方现数：只对 ct-drug-trials、fda-enforcement 各发 1 个请求，不重试；失败的沿用上一次快照里的站上总数，从来没有过的留空。
日期和样例的查询每个来源 60 秒封顶；超时的来源：日期留空，样例退到按入库先后取最新 20 条；再不行就保留这个入口上一次的样例。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from fetch import admin_notice, coverage, deadlinks, plates, reconcile, source_refresh
from store import records

RULES_PATH = Path(__file__).with_name("inventory_rules.json")
SAMPLES = 20
TIMEOUT = "60s"
FIRST_YEAR = 1990
OUTER_KEYS = ("source_url", "first_seen_at", "source_updated_at")  # 三项留痕：外层只留这三个键
MAX_KEY_DEPTH = 6
MAX_KEYS = 400
ATTACHMENTS = 10
API_WATCHES = ("ct-drug-trials", "fda-enforcement")  # 每天各发一个官方请求数总数的入口


def rules() -> dict:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def date_fields(watch_ids: list[str]) -> list[str]:
    """一个来源的日期取哪几个字段、按什么先后：默认来源发布日期、事件时间；这个来源只有一个计划、规则文件里给了它的，用给的。"""
    given = rules()
    if len(watch_ids) == 1 and watch_ids[0] in given["by_watch"]:
        return given["by_watch"][watch_ids[0]]
    return given["default"]


def date_sql(fields: list[str]) -> str:
    """版本里的日期，规整成 YYYY、YYYY-MM 或 YYYY-MM-DD（别的写法当没有）。fields 来自规则文件，不是用户输入。"""
    parts = ", ".join(f"NULLIF(payload->'{name}'->>'value', '')" for name in fields)
    return f"NULLIF(substring(COALESCE({parts}) from '^[0-9]{{4}}(?:-[0-9]{{2}}(?:-[0-9]{{2}})?)?'), '')"


def _run(engine, sql: str, params: dict, timeout: str = TIMEOUT):
    """一条只读查询，自己一个事务，默认 60 秒封顶（夜里的重账）；页面上跟着采集走的轻查询传 2s（fetch/inventory_live.py）。
    超时或出错抛 DBAPIError，不影响别的查询。"""
    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{timeout}'"))
        return list(conn.execute(text(sql), params).mappings())


def key_paths(node, prefix: str, depth: int = 1) -> list[str]:
    """一个值里的键路径：字典的每个键一条，往下到 MAX_KEY_DEPTH 层；列表取第一个元素是字典的往下走，路径里用 [] 表示。"""
    found: list[str] = []
    if depth >= MAX_KEY_DEPTH:
        return found
    if isinstance(node, list) and node and isinstance(node[0], dict):
        return key_paths(node[0], prefix + "[]", depth)
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}"
            found.append(path)
            found.extend(key_paths(value, path, depth + 1))
    return found


def record_keys(payload: dict) -> list[str]:
    """给 A6 的键路径：facts 里的全部，加外层 source_url、first_seen_at、source_updated_at（有值才记）。其余外层键不存。"""
    keys = key_paths(payload.get("facts") or {}, "facts")
    keys += [name for name in OUTER_KEYS if payload.get(name)]
    return keys[:MAX_KEYS]


def _entry_sql() -> str:
    return reconcile.entry_sql()


def spans(engine, source_id: str, fields: list[str], newest_year: int) -> dict[str, tuple[str, str]]:
    """一个来源按入口分组的 {入口: (最早, 最晚)}，年份在 FIRST_YEAR 到明年之间的才算。超时抛 DBAPIError。"""
    day = date_sql(fields)
    sql = (f"SELECT {_entry_sql()} AS entry, min(d) AS lo, max(d) AS hi FROM (SELECT payload, {day} AS d FROM fabric_versions "
           f"WHERE {reconcile._CURRENT} AND source_id = :s) t "
           f"WHERE d IS NOT NULL AND left(d, 4) BETWEEN :a AND :b GROUP BY 1")
    rows = _run(engine, sql, {"s": source_id, "a": str(FIRST_YEAR), "b": str(newest_year + 1)})
    return {row["entry"]: (row["lo"], row["hi"]) for row in rows}


def newest(engine, source_id: str, fields: list[str], sole: bool) -> list[dict]:
    """一个来源每个入口按日期（没有日期的排最后）再按入库先后取最新 SAMPLES 条的 [{version_id, entry, d}]。
    只有一个计划的来源整个来源算一个入口。超时抛 DBAPIError。"""
    day, entry = date_sql(fields), _entry_sql()
    part = "''" if sole else entry
    sql = (f"SELECT version_id, entry, d FROM (SELECT version_id, {entry} AS entry, {day} AS d, row_number() OVER "
           f"(PARTITION BY {part} ORDER BY {day} DESC NULLS LAST, published_seq DESC) AS n FROM fabric_versions "
           f"WHERE {reconcile._CURRENT} AND source_id = :s) t WHERE n <= :k ORDER BY n, entry")
    return [dict(row) for row in _run(engine, sql, {"s": source_id, "k": SAMPLES})]


def newest_by_seq(engine, source_id: str, entry: str | None) -> list[dict]:
    """超时以后的退路：按入库先后取最新 SAMPLES 条（没有日期）。entry 为空是整个来源。"""
    where = f"AND {_entry_sql()} = :e" if entry else ""
    sql = (f"SELECT version_id, {_entry_sql()} AS entry FROM fabric_versions WHERE {reconcile._CURRENT} AND source_id = :s {where} "
           f"ORDER BY published_seq DESC LIMIT :k")
    params = {"s": source_id, "k": SAMPLES, **({"e": entry} if entry else {})}
    return [{**row, "d": None} for row in _run(engine, sql, params)]


def title_of(row: dict) -> str:
    """显示用标题：版本自己的标题；试验没有标题时写"登记号 试验名"（facts.trial_id、facts.official_title）；再没有用记录号。"""
    if row["title"]:
        return row["title"]
    name = " ".join(part for part in (row["trial_id"], row["official_title"]) if part)
    return name or row["source_record_id"] or ""


def details(engine, source_id: str, version_ids: list[str], fields: list[str] | None = None, timeout: str = TIMEOUT) -> dict[str, dict]:
    """这些版本（主键读）的标题、网址、正文开头 500 字、附件名、入口、日期（fields 给的字段）、采到时间。"""
    sql = ("SELECT version_id, source_record_id, payload->>'title' AS title, payload->>'source_url' AS url, "
           f"{_entry_sql()} AS entry, {date_sql(fields or rules()['default'])} AS d, received_at, "
           "left(payload->>'clean_text', 500) AS body, payload->'facts'->>'trial_id' AS trial_id, "
           "payload->'facts'->>'official_title' AS official_title, payload->'facts'->'attachment_record_ids' AS attachments "
           "FROM fabric_versions WHERE version_id = ANY(:ids)")
    rows = {row["version_id"].strip(): dict(row) for row in _run(engine, sql, {"ids": version_ids}, timeout)}
    names = attachment_names(engine, source_id, {i for row in rows.values() for i in (row["attachments"] or [])[:ATTACHMENTS]}, timeout)
    for row in rows.values():
        row["attachment_names"] = [names.get(i) or i.rsplit("/", 1)[-1] for i in (row["attachments"] or [])[:ATTACHMENTS]]
    _gate_bodies(engine, source_id, rows)
    return rows


def _gate_bodies(engine, source_id: str, rows: dict) -> None:
    """没过 PDF 解析质量门的 PDF 版本（clean/parse_gate.py）：正文开头不给，写"解析未过门"。
    只有正文本身是 PDF 识别文字的来源（PDF_TEXT_SOURCES，如 fda_crl）这里有正文；PDF 附件的版本这一栏本来就是空的。"""
    from clean import parse_gate

    if source_id not in parse_gate.PDF_TEXT_SOURCES or not rows:
        return
    if parse_gate.decide(*parse_gate.PDF_TEXT_SOURCES[source_id], "parsed")["status"] == "过门":
        return  # 这类来源整格一个结论，不用逐版本查库
    for version_id in rows:
        rows[version_id]["body"] = "（解析未过门：正文不给，看原件）"
        rows[version_id]["parse_gate"] = "解析未过门"


def attachment_names(engine, source_id: str, record_ids: set[str], timeout: str = TIMEOUT) -> dict[str, str]:
    """附件记录号 → 附件标题（现行版本，按唯一索引 source_id + 记录号读）。"""
    if not record_ids:
        return {}
    sql = ("SELECT source_record_id, payload->>'title' AS title FROM fabric_versions WHERE source_id = :s AND NOT is_demo "
           "AND replaced_by IS NULL AND source_record_id = ANY(:ids)")
    return {row["source_record_id"]: row["title"] for row in _run(engine, sql, {"s": source_id, "ids": sorted(record_ids)}, timeout) if row["title"]}


def first_keys(engine, version_id: str) -> list[str]:
    """一条版本的键路径（去掉 raw_content 那个大字符串再读）。"""
    rows = _run(engine, "SELECT payload - 'raw_content' AS p FROM fabric_versions WHERE version_id = :v", {"v": version_id})
    return record_keys(rows[0]["p"]) if rows else []


def official_totals(rows: list[dict], watches: dict, previous: dict[str, int | None], ask=None) -> list[dict]:
    """ct-drug-trials、fda-enforcement 各发 1 个官方请求（不重试）数站上总数。取不到沿用上一次快照里的站上总数，从来没有过的还是空。
    站上总数有了以后按 M35 同一个式子补 gap（site_total − stored − dup_rows − skipped）和 verdict（coverage.verdict，同一个函数）。
    ask 是发请求的函数，默认 coverage.official_total；测试换桩。"""
    ask = ask or coverage.official_total
    plate = plates.by_watch()
    for row in rows:
        if row["watch_id"] not in API_WATCHES:
            continue
        given = ask(watches[row["watch_id"]]) if row["watch_id"] in watches else None
        total = given if isinstance(given, int) and not isinstance(given, bool) else previous.get(row["watch_id"])
        if total is None:
            continue
        row["site_total"] = total
        row["gap"] = total - row["stored"] - (row["dup_rows"] or 0) - (row["skipped"] or 0)
        row["verdict"] = coverage.verdict(tier=row["tier"], state={"state": row["state"]} if row["state"] else {}, stored=row["stored"],
                                          site_total=total, gap=row["gap"], bottom_reached_at=row["bottom_reached_at"],
                                          tolerance=plate.get(row["watch_id"], {}).get("tolerance"))
    return rows


def watch_row(row: dict, watch, plate: dict | None, scheduled: bool, version: str, at: datetime, seq: int | None = None) -> dict:
    """对账行加上快照要的几项：来源、会不会被调度、清单版本、时间。数字原样。"""
    return {"watch_id": row["watch_id"], "source_id": watch.request.source_id, "tier": row["tier"], "scheduled": scheduled,
            "plates_version": version, "state": row["state"], "verdict": row["verdict"], "stored": row["stored"],
            "site_total": row["site_total"], "gap": row["gap"], "earliest_date": None, "latest_date": None,
            "last_success_at": row["last_success_at"], "bottom_reached_at": row["bottom_reached_at"], "record_keys": [],
            "source_seq": seq, "snapshot_at": at}


def sample_rows(watch_id: str, picked: list[dict], found: dict[str, dict]) -> list[dict]:
    """最新样例：picked 是 [{version_id, d}]（已排好），found 是 details()。没取到详情的版本跳过。"""
    out = []
    for item in picked:
        info = found.get(item["version_id"].strip())
        if info is None:
            continue
        out.append({"watch_id": watch_id, "rank": len(out) + 1, "version_id": item["version_id"].strip(), "title": title_of(info),
                    "dated": item["d"], "url": info["url"], "body_head": info["body"] or "", "attachments": info["attachment_names"]})
    return out


def source_part(engine, source_id: str, group: list, errors: list, year: int) -> tuple[dict, dict]:
    """一个来源（它的计划是 group = [(watch_id, 入口)]）的 ({watch_id: (最早, 最晚)}, {watch_id: [样例挑出的版本]})。
    查询超时的：日期缺这个来源，样例退到按入库先后；退路也失败的这个入口缺，调用方保留它上一次的样例。"""
    ids = [watch_id for watch_id, _ in group]
    fields, sole = date_fields(ids), len(group) == 1 or source_id in reconcile.source_level_sources()
    found_span: dict = {}
    try:
        by_entry = spans(engine, source_id, rules()["default"], year)
        for watch_id, entry in group:
            hits = list(by_entry.values()) if sole else [by_entry[entry]] if entry in by_entry else []
            if hits:
                found_span[watch_id] = (min(lo for lo, _ in hits), max(hi for _, hi in hits))
    except DBAPIError:
        errors.append({"source": source_id, "step": "spans", "error": "timeout_or_failed"})
    picked: dict = {}
    try:
        rows = newest(engine, source_id, fields, sole)
    except DBAPIError:
        errors.append({"source": source_id, "step": "samples", "error": "timeout_fell_back_to_insert_order"})
        rows = None
    for watch_id, entry in group:
        try:
            picked[watch_id] = (rows if sole else [r for r in rows if r["entry"] == entry]) if rows is not None else newest_by_seq(engine, source_id, None if sole else entry)
        except DBAPIError:
            errors.append({"source": source_id, "watch_id": watch_id, "step": "samples", "error": "kept_previous"})
    return found_span, picked


def head_seqs(engine, source_ids: list[str]) -> dict[str, int | None]:
    """每个来源现在最大的发布序号（唯一索引 source_id + published_seq 倒着读第一条）。快照记下它，跟着采集走的轻数从这里往后数。"""
    out = {}
    for source_id in source_ids:
        try:
            rows = _run(engine, "SELECT published_seq FROM fabric_versions WHERE source_id = :s ORDER BY published_seq DESC LIMIT 1", {"s": source_id})
            out[source_id] = rows[0]["published_seq"] if rows else 0
        except DBAPIError:
            out[source_id] = None
    return out


def build_snapshot(official: bool = True, now: datetime | None = None, previous: dict | None = None, ask=None) -> dict:
    """算整份快照，不写库。返回 {"watches": [...], "samples": {watch_id: [...] | None}, "errors": [...], "snapshot_at"}。
    samples 里某个入口是 None：这个入口这次没取到样例，写入时保留它上一次的。"""
    now = now or datetime.now(timezone.utc)
    watches = {watch.id: watch for watch in source_refresh.catalog_watches()}
    engine = records.fabric_engine()
    heads = head_seqs(engine, sorted({watch.request.source_id for watch in watches.values()}))  # 先记序号再对账：之后新入库的算"之后"
    rows, _ = coverage.table()
    by_plate, tiers, version = plates.by_watch(), plates.enabled_tiers(), plates.load()["version"]
    if official:
        rows = official_totals(rows, watches, previous or {}, ask)
    out = [watch_row(row, watches[row["watch_id"]], by_plate.get(row["watch_id"]),
                     bool(by_plate.get(row["watch_id"])) and plates.is_scheduled(by_plate[row["watch_id"]], tiers), version, now,
                     heads.get(watches[row["watch_id"]].request.source_id))
           for row in rows if row["watch_id"] in watches]
    by_id = {row["watch_id"]: row for row in out}
    grouped: dict[str, list] = {}
    for row in out:
        if row["stored"] > 0:
            grouped.setdefault(row["source_id"], []).append((row["watch_id"], watches[row["watch_id"]].request.query))
    samples: dict = {row["watch_id"]: [] for row in out}
    errors: list = []
    for source_id, group in grouped.items():
        found_span, picked = source_part(engine, source_id, group, errors, now.year)
        for watch_id, (lo, hi) in found_span.items():
            by_id[watch_id]["earliest_date"], by_id[watch_id]["latest_date"] = lo, hi
        fill_samples(engine, source_id, picked, samples, by_id, errors)
    return {"watches": out, "samples": samples, "errors": errors, "snapshot_at": now}


def fill_samples(engine, source_id: str, picked: dict, samples: dict, by_id: dict, errors: list) -> None:
    """挑出的版本补上详情，写进 samples；第一条的键路径写进 record_keys。取详情失败的入口记 None（保留上次的）。"""
    for watch_id, items in picked.items():
        try:
            info = details(engine, source_id, [item["version_id"].strip() for item in items]) if items else {}
            samples[watch_id] = sample_rows(watch_id, items, info)
            if samples[watch_id]:
                by_id[watch_id]["record_keys"] = first_keys(engine, samples[watch_id][0]["version_id"])
        except DBAPIError:
            samples[watch_id] = None
            errors.append({"source": source_id, "watch_id": watch_id, "step": "details", "error": "kept_previous"})


def previous_totals(engine) -> dict[str, int | None]:
    """上一次快照里每个入口的站上总数（官方现数取不到时沿用）。表还没有或读不到当作没有。"""
    try:
        return {row["watch_id"]: row["site_total"] for row in _run(engine, "SELECT watch_id, site_total FROM fabric_inventory_watch", {})}
    except DBAPIError:
        return {}


WATCH_COLUMNS = ("watch_id", "source_id", "tier", "scheduled", "plates_version", "state", "verdict", "stored", "site_total", "gap",
                 "earliest_date", "latest_date", "last_success_at", "bottom_reached_at", "record_keys", "source_seq", "snapshot_at")


def write_snapshot(engine, snap: dict) -> None:
    """一个事务：入口行整行更新（没有就加），不在这次名单里的入口行删掉；有新样例的入口换样例，样例是 None 的保留旧的。
    出错整个回滚，旧快照原样。"""
    marks = ", ".join(f":{c}" if c != "record_keys" else "CAST(:record_keys AS jsonb)" for c in WATCH_COLUMNS)
    update = ", ".join(f"{c} = EXCLUDED.{c}" for c in WATCH_COLUMNS[1:])
    with engine.begin() as conn:
        for row in snap["watches"]:
            conn.execute(text(f"INSERT INTO fabric_inventory_watch ({', '.join(WATCH_COLUMNS)}) VALUES ({marks}) "
                              f"ON CONFLICT (watch_id) DO UPDATE SET {update}"), {**row, "record_keys": json.dumps(row["record_keys"])})
        ids = [row["watch_id"] for row in snap["watches"]]
        conn.execute(text("DELETE FROM fabric_inventory_watch WHERE NOT (watch_id = ANY(:ids))"), {"ids": ids})
        conn.execute(text("DELETE FROM fabric_inventory_sample WHERE NOT (watch_id = ANY(:ids))"), {"ids": ids})
        for watch_id, items in snap["samples"].items():
            if items is None:
                continue
            conn.execute(text("DELETE FROM fabric_inventory_sample WHERE watch_id = :w"), {"w": watch_id})
            for item in items:
                conn.execute(text("INSERT INTO fabric_inventory_sample (watch_id, rank, version_id, title, dated, url, body_head, attachments) "
                                  "VALUES (:watch_id, :rank, :version_id, :title, :dated, :url, :body_head, CAST(:attachments AS jsonb))"),
                             {**item, "attachments": json.dumps(item["attachments"], ensure_ascii=False)})


def snapshot(official: bool = True) -> dict:
    """算并写一份快照，返回 {"snapshot_at", "watches", "stored_total", "sample_rows", "errors"}。"""
    engine = records.fabric_engine()
    snap = build_snapshot(official=official, previous=previous_totals(engine))
    write_snapshot(engine, snap)
    logger.info("inventory snapshot written: {} watches", len(snap["watches"]))
    return {"snapshot_at": snap["snapshot_at"].isoformat(), "watches": len(snap["watches"]),
            "stored_total": reconcile.stored_sum(snap["watches"]),
            "sample_rows": sum(len(v) for v in snap["samples"].values() if v), "errors": snap["errors"]}


def with_dead_note(row: dict) -> dict:
    """每个入口加 dead_links（已核实的死链清单里它有几条）；采齐（verdict 是 ok）又有死链的，note 是家底页直接显示的那句。"""
    dead = deadlinks.count(row["watch_id"])
    return {**row, "dead_links": dead, **({"note": f"采齐，另有 {dead} 篇站上死链"} if dead and row["verdict"] == "ok" else {})}


def with_shared_basis(rows: list[dict]) -> list[dict]:
    """专题合计来源（europe_pmc 的 6 个专题计划，fetch/reconcile.py · SHARED_TOPIC_SOURCES）的行：stored 是整个来源的合计（各行相同，
    专题有重叠），不能按行相加。每行加 stored_basis（这类行是 "source_total_overlapping"，别的行 None）、stored_source（这类行的来源，读的人按它分组只算一次）和 stored_share（可以相加的数：
    这个来源在目录里的第一个计划那一行放来源合计，同来源别的行是 0；别的来源等于 stored）。读的人按 stored_share 加总就不会重复。"""
    from fetch.catalog import WATCHES

    source_of, first = {}, {}
    for watch in WATCHES:
        source = watch["request"]["source_id"]
        source_of[watch["id"]] = source
        first.setdefault(source, watch["id"])
    out = []
    for row in rows:
        source = source_of.get(row["watch_id"])
        shared = source in reconcile.SHARED_TOPIC_SOURCES
        out.append({**row, "stored_basis": reconcile.SOURCE_TOTAL_NOTE if shared else None, "stored_source": source if shared else None,
                    "stored_share": row["stored"] if not shared or first[source] == row["watch_id"] else 0})
    return out


def read() -> dict:
    """GET /api/fabric/collection/inventory：快照读出，只读两张小表。{"snapshot_at": 最近一次或 None, "watches": [...], "samples": [...]}。
    watches 每行另带 stored_basis、stored_share（专题合计来源的行不能按 stored 相加，按 stored_share 加）；stored_total 是去重后的总数。"""
    engine = records.fabric_engine()
    watches = _run(engine, "SELECT * FROM fabric_inventory_watch ORDER BY watch_id", {})
    samples = _run(engine, "SELECT * FROM fabric_inventory_sample ORDER BY watch_id, rank", {})
    keep = [c for c in WATCH_COLUMNS if c not in ("source_id",)]
    rows = with_shared_basis([with_dead_note({c: _iso(w[c]) for c in keep}) for w in watches])
    source_of = {w["watch_id"]: w.get("source_id") for w in watches}
    return {"snapshot_at": _iso(max((w["snapshot_at"] for w in watches), default=None)),
            "stored_total": sum(row["stored_share"] for row in rows),
            "watches": rows,
            "samples": [{**{k: v for k, v in s.items()}, "version_id": s["version_id"].strip(),
                         "admin_notice": admin_notice.is_admin_notice(source_of.get(s["watch_id"]), s.get("title"))} for s in samples]}


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value
