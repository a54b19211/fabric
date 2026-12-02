"""对账用的库查询（M35-R4）：一个入口库里现行几条、最近一个读到底的周期里各段回执加起来是多少。
只读，不写库。ops/coverage.py、GET /api/fabric/collection/coverage（fetch/coverage.py）和 fetch/source_refresh.py（读到底时记
reconciled）共用。

回执放在 fabric_runs.coverage（每段一行运行）：rows_listed（列表上走过的条数，M35-R3）、skipped_items、unread_items（条目列表）、
dup_rows（M38 起才有，没有就是 0）。一个周期的各段是同一个来源、同一个 query（入口）的运行，第一段没有续读位置
（request_payload.continuation 为空），后面每段接着前一段。
dup_rows 是整个周期的数（M39-R7）：读取层按周期认重复行，一对重复行被续读切在两段里的，只在读到第二行的那一段记 1 次，
所以各段的 dup_rows 加起来就是这个周期站上重复的行数，这里不用另外去重。
"""

from __future__ import annotations

from sqlalchemy import text

from fetch.catalog import WATCHES

_CURRENT = ("NOT is_demo AND replaced_by IS NULL AND position('#attachment' in source_record_id) = 0")
_SEGMENT = "source_id = :s AND NOT is_demo AND request_payload->>'query' = :q AND state IN ('completed', 'partial')"
_COUNT = "CASE WHEN jsonb_typeof(coverage->'{}') = 'array' THEN jsonb_array_length(coverage->'{}') ELSE 0 END"
_TIMEOUTS = ("CASE WHEN jsonb_typeof(coverage->'attachment_coverage') = 'array' THEN (SELECT count(*) FROM "
             "jsonb_array_elements(coverage->'attachment_coverage') e WHERE e->>'status' = 'attachment_timeout') ELSE 0 END")
_NUMBER = "CASE WHEN coverage->>'{}' ~ '^[0-9]+$' THEN (coverage->>'{}')::bigint END"


# 多个专题计划共用一个来源、记录又没法按计划拆的来源：对账在来源层面按"不重复的现行版本数"计，每个计划行都显示这个来源合计，
# 行上标 stored_basis = source_total_overlapping（计划行之间不能相加；要加总用 stored_sum）。
# 12-02 起是空的：europe_pmc 记录里存的入口不是文章网址，而是"(检索词) AND UPDATE_DATE:[起 TO 止]"（按窗口读，fetch/windows.py），
# entry_sql 把时间窗剥掉就是计划的检索词，按入口数得出每个专题各几篇（一篇只归存下它现行版本的那个专题，6 个专题相加等于来源合计）。
# 机制留着，以后真有拆不开的来源再加进来。
SHARED_TOPIC_SOURCES: frozenset[str] = frozenset()
SOURCE_TOTAL_NOTE = "source_total_overlapping"

# 按时间窗读的来源，存下的入口是"(检索词) AND UPDATE_DATE:[2026-11-24 TO 2026-12-01]"：对账时剥掉外层括号和时间窗（只认这一种写法）。
WINDOW_SUFFIX_LIKE = "%) AND UPDATE_DATE:[%"
WINDOW_PATTERN = r"^\((.*)\) AND UPDATE_DATE:\[[0-9-]+ TO [0-9-]+\]$"


def topic_query(entry: str | None) -> str | None:
    """entry_sql 里剥时间窗的那一步的 Python 版（测试和不走库的地方用）：带时间窗的入口还原成计划的检索词，别的原样。"""
    import re

    if entry is None:
        return None
    found = re.match(WINDOW_PATTERN, entry)
    return found.group(1) if found else entry


# 12-02 归栏规则（不改库里的数据）：入口键是记录自己网址的两条国家药监局文件，按网址结尾归到它们该在的入口。
ENTRY_ALIASES = (
    ("%/20231016102642185.html", "https://www.nmpa.gov.cn/yaopin/ypzhcjd/index.html"),  # 药你知道（第169期）→ nmpa-zhcjd
    ("%/20231025143201178.html", "https://www.nmpa.gov.cn/yaopin/ypzhcjd/index.html"),  # 药你知道（第170期）→ nmpa-zhcjd
)


def entry_sql(alias: str = "") -> str:
    """一条版本属于哪个入口的 SQL 式子：payload.entry，没有就用 payload.source_url，再按 ENTRY_ALIASES 归栏；
    按时间窗读存下的入口剥掉时间窗（WINDOW_PATTERN，先用 LIKE 筛，别的来源不走正则）。
    全部"按入口"的数条数、取样例、小窗取行、轻数都用它，几处口径一致。"""
    p = f"{alias}payload"
    raw = f"COALESCE({p}->>'entry', {p}->>'source_url')"
    whens = " ".join(f"WHEN {p}->>'source_url' LIKE '{like}' AND {p}->>'entry' IS NULL THEN '{entry}'" for like, entry in ENTRY_ALIASES)
    window = f"WHEN {raw} LIKE '{WINDOW_SUFFIX_LIKE}' THEN regexp_replace({raw}, '{WINDOW_PATTERN}', '\\1')"
    return f"CASE {whens} {window} ELSE {raw} END"


def source_level_sources() -> set[str]:
    """库里条数、日期、样例按整个来源算的来源：只有一个计划的，加上专题合计的（SHARED_TOPIC_SOURCES，现在是空的）。"""
    return sole_sources() | set(SHARED_TOPIC_SOURCES)


def stored_sum(rows) -> int:
    """一组对账行（每行有 watch_id、stored）的库里条数合计：专题合计的来源只算一次（各专题行显示的是同一个来源合计）。"""
    source_of = {watch["id"]: watch["request"]["source_id"] for watch in WATCHES}
    seen, total = set(), 0
    for row in rows:
        source = source_of.get(row["watch_id"])
        if source in SHARED_TOPIC_SOURCES:
            if source in seen:
                continue
            seen.add(source)
        total += row["stored"]
    return total


def sole_sources() -> set[str]:
    """计划表里只有一个计划的来源：它的"库里几条"按来源数；有多个计划的来源按入口数。"""
    seen: dict[str, int] = {}
    for watch in WATCHES:
        source = watch["request"]["source_id"]
        seen[source] = seen.get(source, 0) + 1
    return {source for source, count in seen.items() if count == 1}


def stored_counts(conn, watches: list[tuple[str, str, str]]) -> dict[str, int]:
    """watches 是 [(watch_id, source_id, 入口)]；返回 {watch_id: 库里这个入口的现行记录数}，不含附件。
    入口 = payload.entry，没有就用 payload.source_url；一个来源只有一个计划的按来源数；专题合计的来源（SHARED_TOPIC_SOURCES）
    每个计划都是整个来源的不重复现行版本数。"""
    sole = source_level_sources()
    by_source = dict(conn.execute(text(
        f"SELECT source_id, count(*) FROM fabric_versions WHERE {_CURRENT} AND source_id = ANY(:s) GROUP BY 1"),
        {"s": sorted({source for _, source, _ in watches if source in sole})}).all())
    many = [(source, entry) for _, source, entry in watches if source not in sole]
    by_entry = {(source, entry): count for source, entry, count in conn.execute(text(
        f"SELECT source_id, {entry_sql()} AS entry, count(*) FROM fabric_versions "
        f"WHERE {_CURRENT} AND source_id = ANY(:s) AND {entry_sql()} = ANY(:e) "
        "GROUP BY 1, 2"), {"s": sorted({source for source, _ in many}), "e": sorted({entry for _, entry in many})})}
    return {watch_id: by_source.get(source, 0) if source in sole else by_entry.get((source, entry), 0)
            for watch_id, source, entry in watches}


def cycle_dead(conn, source_id: str, query: str, until, dead: set[str]) -> int:
    """这个周期各段的 unread_items 里网址在 dead（已核实的死链清单，fetch/deadlinks.py）里的出现次数；周期的划法同 cycle_tally。
    读到了的网址不在 unread_items 里，不会被数进来。"""
    args = {"s": source_id, "q": query, "u": until}
    first = conn.execute(text(f"SELECT max(created_at) FROM fabric_runs WHERE {_SEGMENT} AND created_at <= :u "
                              "AND request_payload->>'continuation' IS NULL"), args).scalar()
    if first is None:
        return 0
    return int(conn.execute(text(
        "SELECT count(*) FROM fabric_runs CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(coverage->'unread_items') = 'array' "
        "THEN coverage->'unread_items' ELSE '[]'::jsonb END) e "
        f"WHERE {_SEGMENT} AND created_at BETWEEN :f AND :u AND e->>'url' = ANY(:d)"), {**args, "f": first, "d": sorted(dead)}).scalar())


def cycle_tally(conn, source_id: str, query: str, until) -> dict | None:
    """最近一个读到底的周期（读到底的那一段在 until 之前开始）里各段回执之和：
    {"segments", "rows_listed", "skipped", "unread", "dup_rows", "reread_rows", "attachment_timeouts", "pager_overlaps"}（后三个只看不算，M39-R11）；rows_listed 在这个周期的各段回执里一个都没有是 None
    （回执还没记它）；找不到这个周期的运行是 None。
    周期从它最近一次没有续读位置的成功一段算起，到 until（读到底的时刻）为止；失败的一段不算（重读时换了新任务）。"""
    args = {"s": source_id, "q": query, "u": until}
    first = conn.execute(text(f"SELECT max(created_at) FROM fabric_runs WHERE {_SEGMENT} AND created_at <= :u "
                              "AND request_payload->>'continuation' IS NULL"), args).scalar()
    if first is None:
        return None
    row = conn.execute(text(
        f"SELECT count(*) AS segments, sum({_NUMBER.format('rows_listed', 'rows_listed')}) AS rows_listed, "
        f"coalesce(sum({_COUNT.format('skipped_items', 'skipped_items')}), 0) AS skipped, "
        f"coalesce(sum({_COUNT.format('unread_items', 'unread_items')}), 0) AS unread, "
        f"coalesce(sum({_NUMBER.format('dup_rows', 'dup_rows')}), 0) AS dup_rows, "
        f"coalesce(sum({_NUMBER.format('reread_rows', 'reread_rows')}), 0) AS reread_rows, "
        f"coalesce(sum({_COUNT.format('pager_overlaps', 'pager_overlaps')}), 0) AS pager_overlaps, "
        f"coalesce(sum({_TIMEOUTS}), 0) AS attachment_timeouts FROM fabric_runs "
        f"WHERE {_SEGMENT} AND created_at BETWEEN :f AND :u"), {**args, "f": first}).mappings().one()
    return {name: (None if row[name] is None else int(row[name])) for name in
            ("segments", "rows_listed", "skipped", "unread", "dup_rows", "reread_rows", "attachment_timeouts", "pager_overlaps")}
