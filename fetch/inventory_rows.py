"""家底页的"看表"小窗（M55-R11）：一个栏目的记录，一页 50 行，最新入库的在前，只读。

按入库先后翻（published_seq 倒着走），用"这一页最后一条的序号"当游标往后翻（keyset），不用 OFFSET：最大的栏目有 22 万多行。
共多少条不在这里数：页面用快照加跟着采集走的数（fetch/inventory_live.py），每页不 count(*)。
每条查询走来源 + 发布序号的索引，单条 2 秒超时；不做任意列排序，不做全表搜索。
几个入口共用一个来源的栏目（受理品种、默示许可共用 cde_xxgk）：按序号倒着取一小段（SCAN 行），在这一段里按入口筛，不够一页再取下一段，
总共最多花 BUDGET_SECONDS 秒；筛不出来的这一页就少几行，有没有更多看 has_more（游标照样往后走，不会卡在一页上）。
一个栏目跨几个来源（预印本）：每个来源各取一页，按采到的时间合起来取最新的 50 行，游标记每个来源的位置。
单元格取哪些键由调用方给（paths，只许 facts 里的键路径、三个外层键和标题 title；药监公告、协会新闻等栏目的标题存在记录外层）；值太长的在这里截到 CELL 个字，点开看全文走 value()。
"""

from __future__ import annotations

import base64
import json
import re
import time

from fetch import inventory, reconcile, source_refresh
from store import records
from store.record_models import FabricError

PAGE = 50
SCAN = 2000  # 有入口要筛时，每次先看序号倒着数的这么多行
BUDGET_SECONDS = 1.5
TIMEOUT = "2s"
CELL = 300
PATH = re.compile(r"^(facts(\.[^.\[\]'\"]{1,60}){1,6}|title|source_url|first_seen_at|source_updated_at)$")
OUTER = ("source_url", "first_seen_at", "source_updated_at")


def parse_cursor(cursor: str | None) -> dict[str, int]:
    """游标：{来源: 上一页在这个来源最后一条的序号}；没有游标是第一页。坏的游标当第一页处理。"""
    if not cursor:
        return {}
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return {str(k): int(v) for k, v in data.items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def make_cursor(positions: dict[str, int]) -> str:
    return base64.urlsafe_b64encode(json.dumps(positions).encode()).decode()


def plan_sources(plans: list[str]) -> dict[str, list[str | None]]:
    """{来源: [入口 …]}：这个栏目的计划在哪些来源、各读哪些入口。一个来源只有一个计划的整个来源都是（入口 None，不筛）。"""
    watches = {w.id: w for w in source_refresh.catalog_watches()}
    unknown = [p for p in plans if p not in watches]
    if unknown or not plans:
        raise FabricError("unknown_plan", "没有这个计划", 422)
    sole, out = reconcile.source_level_sources(), {}
    for plan in plans:
        source = watches[plan].request.source_id
        entries = out.setdefault(source, [])
        entries.append(None if source in sole else watches[plan].request.query)
    return out


def value_sql(paths: list[str]) -> str:
    """每行要的值：{键路径: 值}，路径用参数传（string_to_array），不拼进语句。"""
    if not paths:
        return "'{}'::jsonb"
    return "(SELECT jsonb_object_agg(p, payload #> string_to_array(p, '.')) FROM unnest(CAST(:paths AS text[])) p)"


def clip(value):
    """单元格：字符串取开头，别的转成紧凑 JSON 再取开头。返回 {"text", "long", "length"}；没有值是 None。"""
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {"text": text[:CELL], "long": len(text) > CELL, "length": len(text)}


def window_floor(engine, source: str, before: int, scan: int) -> int | None:
    """序号倒着数 scan 行里最小的序号（只看索引和一列，不碰正文）；没有更多行是 None。"""
    sql = ("SELECT min(published_seq) AS lo FROM (SELECT published_seq FROM fabric_versions WHERE source_id = :s AND NOT is_demo "
           "AND replaced_by IS NULL AND position('#attachment' in source_record_id) = 0 AND published_seq < :b "
           "ORDER BY published_seq DESC LIMIT :n) w")
    return inventory._run(engine, sql, {"s": source, "b": before, "n": scan}, TIMEOUT)[0]["lo"]


def fetch_rows(engine, source: str, floor: int, before: int, entries: list, paths: list[str], fields: list[str], limit: int) -> list[dict]:
    where = f"AND {inventory._entry_sql()} = ANY(:e)" if entries and entries[0] is not None else ""
    sql = (f"SELECT version_id, published_seq AS seq, received_at, payload->>'source_url' AS url, {inventory.date_sql(fields)} AS d, "
           f"{value_sql(paths)} AS vals FROM fabric_versions WHERE source_id = :s AND NOT is_demo AND replaced_by IS NULL "
           f"AND position('#attachment' in source_record_id) = 0 AND published_seq >= :lo AND published_seq < :b {where} "
           "ORDER BY published_seq DESC LIMIT :k")
    params = {"s": source, "lo": floor, "b": before, "k": limit, "paths": paths, **({"e": [e for e in entries if e]} if where else {})}
    return [dict(row) for row in inventory._run(engine, sql, params, TIMEOUT)]


def source_page(engine, source: str, entries: list, before: int | None, paths: list[str], deadline: float) -> tuple[list[dict], int | None]:
    """一个来源这一页：(行, 下一页从哪个序号往后；到头了是 None)。要按入口筛的，一段一段取到够 PAGE 行或用完预算。"""
    filtered = bool(entries) and entries[0] is not None
    fields = inventory.date_fields([w.id for w in source_refresh.catalog_watches() if w.request.source_id == source])
    position, rows = (before if before is not None else 2**62), []
    while len(rows) < PAGE:
        floor = window_floor(engine, source, position, SCAN if filtered else PAGE - len(rows))
        if floor is None:
            return rows, None
        rows += fetch_rows(engine, source, floor, position, entries, paths, fields, PAGE - len(rows))
        position = rows[-1]["seq"] if len(rows) >= PAGE else floor  # 取满了：从最后一行往后；没取满：这一段都看过了
        if time.monotonic() > deadline:
            break
    return rows, position


def next_position(fetched: list, taken: list, more: int | None, before: int | None) -> int | None:
    """一个来源翻到下一页的位置：0 是这个来源没有更多了；None 是还在第一页的起点（没有游标项）。"""
    if taken:
        if len(taken) < len(fetched):
            return min(r["seq"] for r in taken)
        return 0 if more is None else more
    if fetched:
        return before  # 取到了但这一页没轮到它：位置不动
    return 0 if more is None else more


def page(plans: list[str], paths: list[str], cursor: str | None = None) -> dict:
    """GET .../inventory/rows：{"rows": [...], "cursor": 下一页的游标 | None}。每行 {version_id, seq, received_at, dated, url, cells: {路径: 单元格}}。"""
    if any(not PATH.match(p) for p in paths) or len(paths) > 60:
        raise FabricError("bad_path", "键路径不合规", 422)
    engine, positions, deadline = records.fabric_engine(), parse_cursor(cursor), time.monotonic() + BUDGET_SECONDS
    gathered, more = [], {}
    for source, entries in plan_sources(plans).items():
        if positions.get(source) == 0:
            continue
        rows, more[source] = source_page(engine, source, entries, positions.get(source), paths, deadline)
        gathered += [{**row, "source": source} for row in rows]
    gathered.sort(key=lambda r: (r["received_at"], r["seq"]), reverse=True)
    taken = gathered[:PAGE]
    moved = {s: next_position([r for r in gathered if r["source"] == s], [r for r in taken if r["source"] == s], more[s], positions.get(s))
             for s in more}
    after = {**positions, **{s: v for s, v in moved.items() if v is not None}}
    done = all(after.get(s) == 0 for s in more) or not more
    _gate_cells(engine, taken)
    return {"rows": [shape(r) for r in taken], "cursor": None if done else make_cursor(after)}


HELD_CELL = "（解析未过门：正文不给，看原件）"


def _gate_cells(engine, rows: list[dict]) -> None:
    """没过 PDF 解析质量门的 PDF 版本（clean/parse_gate.py）：正文那几列（facts.text）换成"解析未过门"。"""
    from clean import parse_gate

    if not rows or not any(parse_gate.blocked_path(p) for r in rows for p in (r.get("vals") or {})):
        return
    with engine.begin() as conn:
        held = parse_gate.held(conn, [r["version_id"].strip() for r in rows])
    for r in rows:
        if r["version_id"].strip() in held:
            r["vals"] = {p: (HELD_CELL if parse_gate.blocked_path(p) else v) for p, v in (r.get("vals") or {}).items()}


def shape(row: dict) -> dict:
    vals = row.get("vals") or {}
    return {"version_id": row["version_id"].strip(), "seq": row["seq"], "received_at": row["received_at"].isoformat(), "dated": row["d"],
            "url": row["url"], "cells": {path: clip(vals.get(path)) for path in vals}}


def value(version_id: str, path: str) -> dict:
    """点开一个被截断的单元格：这一条版本里这个键路径的全文（主键读一行）。"""
    if not re.fullmatch(r"[0-9a-f]{64}", version_id) or not PATH.match(path):
        raise FabricError("bad_request", "版本号或键路径不合规", 422)
    from clean import parse_gate

    if parse_gate.blocked_path(path):
        with records.fabric_engine().begin() as conn:
            if parse_gate.held(conn, [version_id]):
                return {"text": HELD_CELL, "parse_gate": "解析未过门"}
    sql = "SELECT payload #> string_to_array(:p, '.') AS v FROM fabric_versions WHERE version_id = :v"
    rows = inventory._run(records.fabric_engine(), sql, {"p": path, "v": version_id}, TIMEOUT)
    if not rows:
        raise FabricError("not_found", "没有这一条", 404)
    full = rows[0]["v"]
    return {"text": full if isinstance(full, str) else json.dumps(full, ensure_ascii=False, indent=1) if full is not None else ""}


_cache: dict = {}
CACHE_SECONDS = 60


def cached_page(plans: list[str], paths: list[str], cursor: str | None) -> dict:
    """同一页（同样的栏目、键、游标）60 秒内共用一份，多少人同时翻也只问库一次；缓存最多留 300 页。"""
    key = (tuple(plans), tuple(paths), cursor or "")
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    result = page(plans, paths, cursor)
    if len(_cache) >= 300:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic(), result)
    return result
