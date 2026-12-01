"""多专题来源（europe_pmc 的 6 个专题计划）：一篇文章被哪些专题检出过。

不另建表、不要迁移：每次读取（fabric_runs 一行）本来就记着这次的检索词（request_payload.query）和读到的全部版本（version_ids，
没变的版本也在里面），只追加不修改。这里把它倒过来读：某几个版本被哪些专题的哪几次读取读到过。
已经读进来的文章不用重读：以前每个专题的读取都留着这两样，查得到。只读；一次最多 100 个版本，按来源 + 时间的索引缩小范围。
"""

from __future__ import annotations

from sqlalchemy import text

from fetch.catalog import WATCHES

_SQL = """
SELECT v.value AS version_id, r.request_payload->>'query' AS query, count(*) AS reads, max(r.created_at) AS last_read
FROM fabric_runs r, jsonb_array_elements_text(r.version_ids) AS v(value)
WHERE r.source_id = :s AND NOT r.is_demo AND r.kind = 'fetch' AND r.state IN ('completed', 'partial')
  AND jsonb_exists_any(r.version_ids, CAST(:ids AS text[])) AND v.value = ANY(:ids)
GROUP BY 1, 2
"""


def topics_of(conn, source_id: str, version_ids: list[str]) -> dict[str, list[dict]]:
    """{版本号: [{"plan": 计划编号或 None, "query": 检索词, "reads": 读到几次, "last_read": 最近一次}]}，每个版本按检索词排序。
    plan 是目录里这个来源下检索词相同的计划；目录里已经没有的检索词（计划改过）是 None，检索词照给。"""
    if not 1 <= len(version_ids) <= 100:
        raise ValueError("一次最多 100 个版本")
    plan_of = {w["request"]["query"]: w["id"] for w in WATCHES if w["request"]["source_id"] == source_id}
    found: dict[str, list[dict]] = {v: [] for v in version_ids}
    for row in conn.execute(text(_SQL), {"s": source_id, "ids": list(version_ids)}).mappings():
        found[row["version_id"]].append({"plan": plan_of.get(row["query"]), "query": row["query"], "reads": row["reads"],
                                         "last_read": row["last_read"]})
    return {v: sorted(items, key=lambda i: i["query"] or "") for v, items in found.items()}
