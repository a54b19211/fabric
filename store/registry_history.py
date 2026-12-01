"""M65：登记库试验的历史版本（取自 AACT 按月归档）。

放哪：单独一张表 fabric_registry_history（V063），不进 fabric_versions。所以：不占 published_seq、不进 /changes 和 /records
的任何读取、不进清洗和索引、不被雷达的监测或 S1 看见；它只给回放评测和月报序列读（读法见本文件的 history / changes）。
一个试验每个归档月份最多一行，只存雷达盯的几项；同一试验相邻两个归档月份这几项没变就不再存。
精度：按月归档，只知道变化发生在某月到某月之间，不知道哪一天。
出处：来自 AACT（CTTI），数据源自 ClinicalTrials.gov。
"""

import re

ORIGIN = "aact_monthly_archive"
PRECISION_NOTE = "按月归档，变化发生在某月到某月之间"
CITE = "来自 AACT（CTTI）"
TRACKED = ("status", "primary_completion_date", "enrollment", "phase", "lead_sponsor")
COLUMNS = ("nct_id", "archive_month", "status", "primary_completion_date", "enrollment", "phase", "lead_sponsor",
           "snapshot_id", "snapshot_created_at", "archive_file", "archive_size_bytes", "origin")


def norm_status(value: str) -> str:
    """2024-06 及以前的归档写 Title Case（Active, not recruiting），2024-09 起大写下划线；统一成大写下划线。"""
    out = re.sub(r"[^A-Z]+", "_", (value or "").upper()).strip("_")
    return "UNKNOWN" if out == "UNKNOWN_STATUS" else out  # 旧归档写 Unknown status，新归档写 UNKNOWN


def norm_phase(value: str) -> list[str]:
    out = []
    for part in (value or "").split("/"):
        part = part.strip().upper().replace("NOT APPLICABLE", "NA").replace("EARLY PHASE", "EARLY_PHASE").replace(" ", "")
        if part:
            out.append(part)
    return out


def tracked(row: dict) -> dict:
    """归档 tsv 的一行 → 雷达盯的几项（统一写法）。空值用 None。"""
    enroll = (row.get("enrollment") or "").strip()
    return {
        "status": norm_status(row.get("overall_status", "")) or None,
        "primary_completion_date": (row.get("primary_completion_date") or "").strip() or None,
        "enrollment": int(enroll) if enroll.isdigit() else None,
        "phase": norm_phase(row.get("phase", "")),
        "lead_sponsor": (row.get("lead_sponsor") or "").strip() or None,
    }


def delta_rows(months, previous=None):
    """按月份顺序一个月一个月地给出“要存的行”：试验第一次出现，或这几项和它上一个归档月份不同。
    months：[(月份, 迭代器 of 归档 tsv 行 dict)]，必须按月份从早到晚。previous：{nct: 上一个月的几项}，会被就地更新。
    产出 (月份, 行 dict) ，行里带 nct_id 和几项。"""
    last = {} if previous is None else previous
    for month, rows in months:
        for r in rows:
            nct = r["nct_id"]
            now = tracked(r)
            if last.get(nct) == now:
                continue
            last[nct] = now
            yield month, {"nct_id": nct, **now}


def changes(rows):
    """一个试验按月份排好的历史行 → 相邻两个归档月份之间变了什么。每条标明“按月归档，变化发生在 A 到 B 之间”。"""
    out = []
    ordered = sorted(rows, key=lambda r: r["archive_month"])
    for before, after in zip(ordered, ordered[1:]):
        for field in TRACKED:
            if before.get(field) != after.get(field):
                out.append({
                    "field": field,
                    "from_month": before["archive_month"],
                    "to_month": after["archive_month"],
                    "old": before.get(field),
                    "new": after.get(field),
                    "precision": "month",
                    "note": PRECISION_NOTE,
                    "source": CITE,
                })
    return out


def bridge_to_current(rows, current: dict, first_current_month: str):
    """历史版本排在现行版之前：把最后一个归档版本和现行版（fabric 的 facts，字段已规整成同样几项）接起来，
    给出“某归档月份到现行版之间”的变化。标 precision=month、current=True；这些只供回放评测和月报序列。"""
    if not rows:
        return []
    last = sorted(rows, key=lambda r: r["archive_month"])[-1]
    out = []
    for field in TRACKED:
        if last.get(field) != current.get(field):
            out.append({
                "field": field,
                "from_month": last["archive_month"],
                "to_month": first_current_month,
                "old": last.get(field),
                "new": current.get(field),
                "precision": "month",
                "note": PRECISION_NOTE,
                "source": CITE,
                "to_current": True,
            })
    return out


def history(conn, nct: str):
    """一个试验的全部历史行（早到晚）。conn：SQLAlchemy 连接。只读。"""
    from sqlalchemy import text

    return [dict(r) for r in conn.execute(text(
        "SELECT " + ", ".join(COLUMNS) + " FROM fabric_registry_history WHERE nct_id=:n ORDER BY archive_month"),
        {"n": nct}).mappings()]


def public_row(row: dict) -> dict:
    """接口里一个历史版本的样子：几项加出处，标明按月归档、不是当天采的。"""
    created = row.get("snapshot_created_at")
    return {
        "nct_id": row["nct_id"],
        "archive_month": row["archive_month"],
        "snapshot_id": row.get("snapshot_id"),
        "snapshot_created_at": created.isoformat() if hasattr(created, "isoformat") else created,
        "archive_file": row.get("archive_file"),
        "facts": {k: row.get(k) for k in TRACKED},
        "precision": "month",
        "note": PRECISION_NOTE,
        "source": CITE,
        "origin": row.get("origin") or ORIGIN,
    }


def series_of(rows):
    """一批历史行（可含多个试验）→ {登记号: {"versions": [...], "changes": [...]}}。版本是“从这个归档月份起的样子”
    （没变的月份不重复存，所以某个时间的样子 = 不晚于它的最后一行）；changes 是相邻两个存下的版本之间的变化。"""
    by_nct = {}
    for r in rows:
        by_nct.setdefault(r["nct_id"], []).append(r)
    out = {}
    for nct, items in by_nct.items():
        items = sorted(items, key=lambda r: r["archive_month"])
        out[nct] = {"versions": [public_row(r) for r in items], "changes": changes(items)}
    return out


def series(nct_ids):
    """只读：按登记号取历史版本和变化（接口 /api/fabric/registry-history 用）。"""
    from sqlalchemy import text

    from store.records import fabric_engine

    ids = sorted({n.strip().upper() for n in nct_ids if n and n.strip()})
    with fabric_engine().connect() as conn:
        rows = [dict(r) for r in conn.execute(text(
            "SELECT " + ", ".join(COLUMNS) + " FROM fabric_registry_history WHERE nct_id = ANY(:ids) "
            "ORDER BY nct_id, archive_month"), {"ids": ids}).mappings()]
    got = series_of(rows)
    return {"source": CITE, "note": PRECISION_NOTE, "precision": "month",
            "trials": {n: got.get(n, {"versions": [], "changes": []}) for n in ids}}
