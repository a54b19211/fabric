"""家底页里跟着采集走的轻数（M55-R2 第一层）：每个入口"昨晚对账以后又新入库几条"、每个来源最近一次采到的时间、每个来源最新 20 条。
页面上的条数 = 昨晚快照里的 stored（fetch/inventory.py，M35 对账的数）+ 这里数出来的"之后新入库的"。

每条查询都走索引，单条 2 秒超时，不硬扫：
  head     最新一条版本（来源 + 发布序号的唯一索引，倒着读 1 条）：序号、采到的时间、入口
  added    快照记下的序号以后新出现的记录数（来源 + 发布序号的索引范围；"这条记录以前没有版本"用 来源 + 是否演示 + 记录号 + 序号 的索引逐条探一下）
           只有一个计划的来源直接数；有几个计划的来源要知道各入口，只读这些新行的入口（最多 CAP 行，超过就不拆，这个来源本轮沿用上一次的）
  newest   最新 20 条（来源 + 发布序号的唯一索引，倒着读，条件在索引行上过滤），再按版本号（主键）取详情
超时、出错、超过总预算：这一项沿用上一次读到的值，并把"那个值是几点几分读的"（as_of）一起交出去，页面标在数旁边。没有上一次的是 None。
同一份结果缓存 CACHE_SECONDS 秒：多少人同时看，库里 60 秒只问一次（同一时刻只有一个在问，别的等着拿同一份）。
没有快照（还没跑过 ops/inventory.py snapshot）的入口没有起点，不数。
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from sqlalchemy.exc import DBAPIError

from fetch import admin_notice, inventory, reconcile, source_refresh
from store import records

CACHE_SECONDS = 60
TIMEOUT = "2s"
BUDGET_SECONDS = 20  # 一轮全部来源的总预算；用完了剩下的来源沿用上一次的
CAP = 20000  # 一个来源一轮最多看多少条新行来拆入口
RECENT_SECONDS = 600  # 最近一条是 10 分钟以内入库的，那个入口算"正在采"
NEWEST = 20

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "value": None}
_last: dict = {}  # 上一次读到的值：{(来源, 项): (值, 读到的时刻)}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _remember(key, value, at: datetime):
    _last[key] = (value, at)
    return value, at


def _stale(key):
    """沿用上一次的值和它的时刻；从来没读到过是 (None, None)。"""
    return _last.get(key, (None, None))


def head(engine, source_id: str) -> dict | None:
    """这个来源最新一条版本：{"seq", "received_at", "age", "entry"}；来源没有版本是 {}。"""
    sql = ("SELECT published_seq AS seq, received_at, EXTRACT(EPOCH FROM clock_timestamp() - received_at) AS age, "
           f"{inventory._entry_sql()} AS entry FROM fabric_versions WHERE source_id = :s AND NOT is_demo "
           "ORDER BY published_seq DESC LIMIT 1")
    rows = inventory._run(engine, sql, {"s": source_id}, TIMEOUT)
    return dict(rows[0]) if rows else {}


_FIRST = ("NOT v.is_demo AND position('#attachment' in v.source_record_id) = 0 AND NOT EXISTS (SELECT 1 FROM fabric_versions o "
          "WHERE o.source_id = v.source_id AND o.is_demo = v.is_demo AND o.source_record_id = v.source_record_id "
          "AND o.published_seq < v.published_seq)")


def added_total(engine, source_id: str, since_seq: int) -> int:
    """快照以后这个来源新出现的记录数（这条记录以前没有版本；附件不算）。"""
    sql = f"SELECT count(*) AS n FROM fabric_versions v WHERE v.source_id = :s AND v.published_seq > :m AND {_FIRST}"
    return int(inventory._run(engine, sql, {"s": source_id, "m": since_seq}, TIMEOUT)[0]["n"])


def added_by_entry(engine, source_id: str, since_seq: int) -> dict[str, int] | None:
    """同上，按入口拆（几个计划共用一个来源时）。新行超过 CAP 不拆，返回 None。"""
    sql = (f"SELECT {inventory._entry_sql()} AS entry, count(*) AS n FROM (SELECT v.payload FROM fabric_versions v WHERE v.source_id = :s "
           f"AND v.published_seq > :m AND {_FIRST} ORDER BY v.published_seq LIMIT :cap) t GROUP BY 1")
    rows = inventory._run(engine, sql, {"s": source_id, "m": since_seq, "cap": CAP}, TIMEOUT)
    counted = {row["entry"]: int(row["n"]) for row in rows}
    return None if sum(counted.values()) >= CAP else counted


def newest_ids(engine, source_id: str) -> list[str]:
    """最新 NEWEST 条现行版本的版本号（附件不算），新的在前。"""
    sql = ("SELECT version_id FROM fabric_versions WHERE source_id = :s AND NOT is_demo AND replaced_by IS NULL "
           "AND position('#attachment' in source_record_id) = 0 ORDER BY published_seq DESC LIMIT :k")
    return [row["version_id"].strip() for row in inventory._run(engine, sql, {"s": source_id, "k": NEWEST}, TIMEOUT)]


def source_plans(watches) -> dict[str, list]:
    """{来源: [(计划, 入口)]}。"""
    out: dict[str, list] = {}
    for watch in watches:
        out.setdefault(watch.request.source_id, []).append((watch.id, watch.request.query))
    return out


def plan_of(entry: str | None, group: list, sole: bool) -> str | None:
    if sole:
        return group[0][0]
    return next((watch_id for watch_id, query in group if query == entry), None)


def one_source(engine, source_id: str, group: list, seq: int, deadline: float) -> dict:
    """一个来源这一轮的轻数：每一项各自超时、各自沿用上一次。"""
    sole = len(group) == 1 or source_id in reconcile.source_level_sources()
    out: dict = {"added": {}, "added_as_of": None, "newest_at": None, "newest_as_of": None, "collecting_plan": None, "samples": [],
                 "samples_as_of": None}
    if time.monotonic() > deadline:
        return stale_source(source_id, out)
    try:
        top = head(engine, source_id)
        now = _now()
        _remember((source_id, "head"), top, now)
        out["newest_at"], out["newest_as_of"] = (top.get("received_at"), now) if top else (None, now)
        if top and top["age"] is not None and top["age"] <= RECENT_SECONDS:
            out["collecting_plan"] = plan_of(top.get("entry"), group, sole)
        counts = added_counts(engine, source_id, seq, group, sole, top)
        out["added"], out["added_as_of"] = _remember((source_id, "added"), counts, _now())
    except DBAPIError:
        out["added"], out["added_as_of"] = _stale((source_id, "added"))
        out["newest_at"], out["newest_as_of"] = (_stale((source_id, "head"))[0] or {}).get("received_at"), _stale((source_id, "head"))[1]
    return with_samples(engine, source_id, group, sole, out)


def added_counts(engine, source_id: str, seq: int, group: list, sole: bool, top: dict) -> dict:
    """{计划: 快照以后新出现的记录数}（None：新行太多没拆，沿用上一次）。来源最新序号没超过快照的序号就是全 0，不用再问。"""
    if not top or top["seq"] <= seq:
        return {watch_id: 0 for watch_id, _ in group}
    if sole:
        return {group[0][0]: added_total(engine, source_id, seq)}
    return added_by_entry_plans(engine, source_id, seq, group, sole)


def added_by_entry_plans(engine, source_id: str, seq: int, group: list, sole: bool) -> dict | None:
    counted = added_by_entry(engine, source_id, seq)
    if counted is None:
        return {watch_id: None for watch_id, _ in group}
    found = {watch_id: 0 for watch_id, _ in group}
    for entry, n in counted.items():
        plan = plan_of(entry, group, sole)
        if plan:
            found[plan] += n
    return found


def with_samples(engine, source_id: str, group: list, sole: bool, out: dict) -> dict:
    try:
        ids = newest_ids(engine, source_id)
        found = inventory.details(engine, source_id, ids, timeout=TIMEOUT) if ids else {}
        rows = []
        for vid in ids:
            info = found.get(vid)
            if info:
                title = inventory.title_of(info)
                rows.append({"watch_id": plan_of(info["entry"], group, sole), "version_id": vid, "title": title,
                             "dated": info["d"], "url": info["url"], "body_head": info["body"] or "", "attachments": info["attachment_names"],
                             "received_at": info["received_at"], "admin_notice": admin_notice.is_admin_notice(source_id, title)})
        out["samples"], out["samples_as_of"] = _remember((source_id, "samples"), rows, _now())
    except DBAPIError:
        out["samples"], out["samples_as_of"] = _stale((source_id, "samples"))
        out["samples"] = out["samples"] or []
    return out


def stale_source(source_id: str, out: dict) -> dict:
    out["added"], out["added_as_of"] = _stale((source_id, "added"))
    out["samples"], out["samples_as_of"] = _stale((source_id, "samples"))
    out["samples"] = out["samples"] or []
    return out


TOTALS_TIMEOUT = "5s"


def source_totals(engine) -> dict[str, int]:
    """{来源: 库里这个来源现在的现行记录数（不含附件、不含演示）}：一条分组查询，只走索引，不到半秒。页面用它做两件事：只有一个计划的来源
    （和专题合计的来源）的条数直接取它，免得"快照以后新出现"的数漏掉采集时还没提交的几批；有多个计划的来源用它减去各栏目条数得出
    "未归栏"（挂不到任何入口的原件）。读不到沿用上一次的（见 _last），从没读到过是空。"""
    key = ("*", "totals")
    try:
        rows = inventory._run(engine, f"SELECT source_id, count(*) AS n FROM fabric_versions WHERE {reconcile._CURRENT} GROUP BY 1", {}, TOTALS_TIMEOUT)
    except DBAPIError:
        return _stale(key)[0] or {}
    return _remember(key, {row["source_id"]: int(row["n"]) for row in rows}, _now())[0]


def run_states(engine, watches) -> dict[str, dict] | None:
    """{计划: {"active_run": 有没有活动的运行（状态里有 active_run_id）, "in_schedule": 在不在调度名单里}}。
    名单读本进程的 DATAFABRIC_WATCHES（调度的环境变量）；本进程没有这个变量就取不到，in_schedule 是 None，页面只按有没有活动的运行分。
    一条 67 行小表的查询，超时或出错是 None。"""
    keys = {source_refresh._key(watch): watch.id for watch in watches}
    sql = "SELECT watch_key, (state ->> 'active_run_id') IS NOT NULL AS active FROM fabric_source_watches WHERE watch_key = ANY(:k)"
    try:
        found = {row["watch_key"]: bool(row["active"]) for row in inventory._run(engine, sql, {"k": list(keys)}, TIMEOUT)}
    except DBAPIError:
        return None
    listed = {watch.id for watch in source_refresh.scheduled_watches()} if os.environ.get("DATAFABRIC_WATCHES") is not None else None
    return {watch_id: {"active_run": found.get(key, False), "in_schedule": None if listed is None else watch_id in listed}
            for key, watch_id in keys.items()}


def compute() -> dict:
    """一轮：从快照表读各来源的起点序号，再逐来源问库。"""
    engine = records.fabric_engine()
    deadline = time.monotonic() + BUDGET_SECONDS
    base = inventory._run(engine, "SELECT watch_id, source_id, stored, source_seq FROM fabric_inventory_watch", {}, TIMEOUT)
    seq_of = {row["source_id"]: row["source_seq"] for row in base if row["source_seq"] is not None}
    plans = source_plans([w for w in source_refresh.catalog_watches() if w.request.source_id in seq_of])
    states = run_states(engine, source_refresh.catalog_watches())
    totals, whole = source_totals(engine), reconcile.source_level_sources()
    sources = {source_id: one_source(engine, source_id, group, seq_of[source_id], deadline) for source_id, group in plans.items()}
    for source_id, source in sources.items():
        source["total"] = totals.get(source_id)  # 库里这个来源现在的现行条数；whole：整个来源都归它的计划（一个计划，或专题合计）
        source["whole"] = source_id in whole or len(plans[source_id]) == 1
    return {"asked_at": _now(), "plan_runs": states, "sources": sources}


def live(force: bool = False) -> dict:
    """GET .../inventory/live：60 秒内同一份；过了才问库，同一时刻只有一个在问。"""
    with _lock:
        if not force and _cache["value"] is not None and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
        try:
            value = jsonable(compute())
        except DBAPIError:  # 连快照表都读不到：沿用上一份，没有就是空
            value = _cache["value"] or {"asked_at": _now().isoformat(), "sources": {}}
        _cache["value"], _cache["at"] = value, time.monotonic()
        return value


def jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value
