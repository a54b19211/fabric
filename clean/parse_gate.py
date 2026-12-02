"""PDF 解析质量门（产品 12-02 定的硬门）：PDF 附件的解析结果进知识库检索、给抽取之前先过这道门。

门按"文种 × 解析通道"一格一格定（抽检结论见 /data/docs/开发线-2号/PDF门/结论.md）：
- 正文：每格抽 200 句对原件，断坏（句子被行尾、页尾、页眉页脚、分栏切断或插断，汉字间多空格，英文断词没连回）≤2% 才过；
- 表格：每格至少 30 份带表的，逐格对原件，整表正确率 ≥95% 才过。
一份 PDF 附件的发布状态（status）：
- 过门：这一格正文过了。表格没过的，表格那几行换成同样长度的"〔表格未过质量门……〕"（字的偏移不变，定位照常）；
- 暂缓：这一格没过、没抽检过（份数不够、新通道、新文种）。解析结果不送知识库、不给抽取，原件照常能回看；
- 失败：解析本身没出正文（failed / unsupported / incomplete）。
不是 PDF 的附件、不是附件的版本不归这道门管（返回 None）；例外是 PDF_TEXT_SOURCES（FDA 完整回应函：正文是 FDA 从 PDF 识别的）。

这里只读，不写库：状态按版本的来源、父公告类别、解析方法现算。门的结论改了只改 CELLS，重启用到它的服务即生效。
"""

from __future__ import annotations

import json
import re

from sqlalchemy import text

RULES_VERSION = "pdfgate.v3-20261203"

# 解析通道：attachment_parse 的 parse_method（同 sha256 复用的记作原来的方法）
CHANNELS = {"pypdf_text": "pypdf_text", "mineru_cloud": "云端 MinerU", "mineru": "本地 MinerU",
            "openfda_text": "openFDA 给的文字（FDA 从 PDF 识别）"}
# 不是附件、但正文本身是别人从 PDF 识别出来的来源：FDA 完整回应函（openFDA 的 text 字段，原件是 PDF）。
# 主人 12-03 把它列进 PDF 门六个文种之一，同样过门
PDF_TEXT_SOURCES = {"fda_crl": ("FDA完整回应函", "openfda_text")}

# 主人 12-03 定的刹车：真实抽检报告（四个硬数）交出、产品认过之前，所有 PDF 文种一律暂缓。
# 产品认过的格才写进 BODY_PASS（值写依据和认可日期）；表格认过的写进 TABLES_PASS。现在两张都是空的。
BODY_PASS: dict[tuple[str, str], str] = {}
TABLES_PASS: dict[tuple[str, str], str] = {}
# 抽检正文达标、但还没经产品认可的格：照样暂缓，只是原因写明
BODY_MEASURED_OK = {
    ("港股定期报告", "mineru_cloud"): "200 句断坏约 0.4%",
    ("A股定期报告", "pypdf_text"): "200 句断坏 1.0%",
}
# 抽检过、没过的格（只用来写明原因；不在 BODY_PASS 里的都暂缓）
BODY_FAIL = {
    ("指导原则", "pypdf_text"): "断坏约 2.5%", ("港股公告", "mineru_cloud"): "断坏约 3.5%",
    ("A股公告", "mineru_cloud"): "断坏约 7.1%", ("药审中心附件", "pypdf_text"): "断坏约 7.8%",
    ("药监局附件", "pypdf_text"): "断坏约 9.3%", ("A股公告", "pypdf_text"): "断坏约 10.7%",
    ("FDA附件", "pypdf_text"): "断坏约 16%", ("其他", "pypdf_text"): "断坏约 16%",
    ("港股定期报告", "pypdf_text"): "断坏约 19.5%", ("港股公告", "pypdf_text"): "断坏约 36%",
}
TABLE_MARK = "〔表格未过质量门，以原件为准〕"


def channel(parse_method: str | None) -> str:
    method = (parse_method or "").replace("reused_same_sha256:", "")
    return method.split(":")[0] or "none"


def doc_kind(source_id, title=None, parent_summary=None, parent_title=None) -> str:
    """文种（第一版规则）。说明书、审评报告、招股书、警告信库里还没有对应 PDF，来了先落到"其他"或所属来源，照样暂缓。"""
    s, ps, pt = source_id, parent_summary or "", parent_title or ""
    if s == "hkex_reports":
        return "港股定期报告"
    if s == "hkex":
        if re.search(r"財務報表/環境、社會及管治資料 - \[[^]]*(年報|中期/半年度報告)", ps):
            return "港股定期报告"
        if re.search(r"上市文件|招股章程", ps):
            return "港股招股书"
        return "港股公告"
    if s == "cninfo":
        if re.fullmatch(r"\s*\d{4}年(年度报告|半年度报告|第?[一三]季度报告|一季度报告|三季度报告)\s*", pt):
            return "A股定期报告"
        return "A股公告"
    return {"cde": "药审中心附件", "cde_zdyz": "指导原则", "nmpa": "药监局附件",
            "fda_drug_safety": "FDA附件", "fda_press": "FDA附件"}.get(s, "其他")


def decide(kind: str, chan: str, parse_status: str | None) -> dict:
    """一格的门结论 → 发布状态。"""
    cell = (kind, chan)
    base = {"rules": RULES_VERSION, "doc_kind": kind, "channel": CHANNELS.get(chan, chan)}
    if parse_status != "parsed":
        return {**base, "status": "失败", "reason": "解析没有出正文（%s）" % (parse_status or "未解析"),
                "tables": "无"}
    tables = "过门" if cell in TABLES_PASS else "未过门"
    if cell in BODY_PASS:
        return {**base, "status": "过门", "reason": BODY_PASS[cell], "tables": tables}
    if cell in BODY_MEASURED_OK:
        return {**base, "status": "暂缓", "tables": tables,
                "reason": "正文抽检达标（" + BODY_MEASURED_OK[cell] + "），等抽检报告交出、产品认可"}
    why = BODY_FAIL.get(cell, "这一格还没抽检（份数不够或新通道、新文种）")
    return {**base, "status": "暂缓", "reason": "正文没过门：" + why, "tables": tables}


_GATE_SQL = """
SELECT v.version_id, v.source_id, v.payload->>'title' AS title,
       d.status, d.parse_method, d.file_ext,
       (SELECT p.payload->'facts'->'structured'->>'summary' FROM fabric_attachment_links k
          JOIN fabric_versions p ON p.version_id=k.parent_version_id
         WHERE k.attachment_version_id=v.version_id ORDER BY k.created_at LIMIT 1) AS parent_summary,
       (SELECT p.payload->>'title' FROM fabric_attachment_links k
          JOIN fabric_versions p ON p.version_id=k.parent_version_id
         WHERE k.attachment_version_id=v.version_id ORDER BY k.created_at LIMIT 1) AS parent_title
FROM fabric_versions v
JOIN LATERAL (SELECT status, parse_method, file_ext FROM derived_clean_text
              WHERE version_id=v.version_id AND processor_version=:pv
              ORDER BY attempt DESC LIMIT 1) d ON true
WHERE v.version_id=ANY(:ids) AND v.payload->'facts'->>'role'='attachment'
  AND (d.file_ext='.pdf' OR v.payload->'facts'->>'file_ext'='.pdf')
"""


def gates(conn, version_ids) -> dict:
    """{version_id: 门结论}；只含 PDF 附件（其余版本不归这道门管，不在结果里）。只读。"""
    from clean import attachment_parse

    ids = list(version_ids)
    if not ids:
        return {}
    rows = conn.execute(text(_GATE_SQL), {"ids": ids, "pv": attachment_parse.PROCESSOR_VERSION}).mappings()
    out = {r["version_id"]: decide(doc_kind(r["source_id"], r["title"], r["parent_summary"], r["parent_title"]),
                                   channel(r["parse_method"]), r["status"]) for r in rows}
    for version_id, source_id in conn.execute(text(
            "SELECT version_id, source_id FROM fabric_versions WHERE version_id=ANY(:ids) AND source_id=ANY(:sources)"),
            {"ids": ids, "sources": list(PDF_TEXT_SOURCES)}):
        out[version_id] = decide(*PDF_TEXT_SOURCES[source_id], "parsed")
    return out


def mask_tables(body: str, segments=None) -> str:
    """表格（连续的 | 开头的行）换成同样长度的标记，每行长度不变：偏移、段落定位都不动。"""
    if not body or "|" not in body:
        return body
    out, offset, left = [], 0, ""
    in_table = False
    for line in body.split("\n"):
        if line.lstrip().startswith("|"):
            if not in_table:  # 一张表的第一行：标记从这里写起，一行写不下接着写在下一行（换行位置不动）
                left = TABLE_MARK[:-1] + _page_note(segments, offset) + TABLE_MARK[-1]
            new, left = left[:len(line)], left[len(line):]
            line = new + " " * (len(line) - len(new))
            in_table = True
        else:
            in_table = False
        out.append(line)
        offset += len(line) + 1
    return "\n".join(out)


def _page_note(segments, offset) -> str:
    for s in segments or []:
        if s.get("page") and s.get("start", 0) <= offset < s.get("end", 0) + 2:
            return "，见原件第 %s 页" % s["page"]
    return ""


def apply(gate: dict | None, body: str, segments=None) -> str | None:
    """按门结论给出可以送出去的正文：不归门管 → 原样；过门 → 表格没过的遮掉表格；暂缓、失败 → None（不送）。"""
    if gate is None:
        return body
    if gate["status"] != "过门":
        return None
    return body if gate["tables"] == "过门" else mask_tables(body, segments)


HELD_STATE = "held_by_parse_gate"


def screen(result: dict, *, nested: bool) -> dict:
    """接口出口（/clean-text nested=True、/derived-text nested=False）：给 PDF 附件的每一项标上 parse_gate；
    暂缓、失败的改成 state=held_by_parse_gate、去掉正文和段落（抽取拿不到）；过门的遮掉没过门的表格（偏移不变）。"""
    from store.records import fabric_engine

    versions = result.get("versions") or {}
    ids = [v for v, e in versions.items() if e.get("state") == "processed"]
    if not ids:
        return result
    with fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        found = gates(conn, ids)
    for version_id, gate in found.items():
        entry = versions[version_id]
        entry["parse_gate"] = gate
        holder = entry.get("clean") if nested else entry
        if holder is None:
            continue
        if gate["status"] != "过门":
            entry["state"] = HELD_STATE
            for key in ("text", "segments", "text_sha256"):
                holder.pop(key, None)
            if "quality" in entry:
                entry["quality"] = {"level": "隔离", "basis": "parse_gate"}
        elif gate["tables"] != "过门" and holder.get("text"):
            holder["text"] = mask_tables(holder["text"], holder.get("segments"))
    result["parse_gate_rules"] = RULES_VERSION
    result.setdefault("limitations", []).append(
        "PDF 附件过 PDF 解析质量门（" + RULES_VERSION + "）：state=held_by_parse_gate 是这一文种和解析通道还没过门"
        "（暂缓）或解析失败，正文不给；表格没过门的，表格那几行换成同样长度的标记。原件照常从 /versions/{id}/original 回看")
    return result


HELD_NOTE = "解析未过门：这份 PDF 的解析正文没过 PDF 解析质量门，不给正文；原件从 /versions/{id}/original 回看"
# 版本里装着"从 PDF 解析/识别出来的正文"的地方（/records、/versions、/changes、/raw、家底小窗都从这里出）：
# 投影正文 clean_text、facts 里的 text（FDA 完整回应函的 openFDA 识别文字）、原件 JSON 里的 text 字段
TEXT_FACT_KEYS = ("text",)


def held(conn, version_ids) -> dict:
    """{version_id: 门结论}，只含没过门（暂缓、失败）的 PDF 版本。只读。"""
    return {v: g for v, g in gates(conn, version_ids).items() if g["status"] != "过门"}


def _gate_mark(gate: dict) -> dict:
    return {"status": gate["status"], "state": "解析未过门", "doc_kind": gate.get("doc_kind"),
            "channel": gate.get("channel"), "reason": gate.get("reason"), "rules": RULES_VERSION, "note": HELD_NOTE}


def redact_raw(raw: str) -> str:
    """原件 JSON 去掉正文字段（openFDA 的 text）；不是 JSON 或没有正文字段的原样返回。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if not isinstance(data, dict) or not any(k in data for k in TEXT_FACT_KEYS):
        return raw
    return json.dumps({k: v for k, v in data.items() if k not in TEXT_FACT_KEYS}, ensure_ascii=False)


def redact_records(conn, records: list) -> list:
    """一页版本（VersionRecord）里没过门的 PDF 版本：投影正文清空、facts 和定位去掉 text、原件 JSON 去掉 text，
    标上 parse_gate（状态"解析未过门"）。别的版本原样。只读（门的状态现算）。"""
    found = held(conn, [r.version_id for r in records]) if records else {}
    if not found:
        return records
    out = []
    for r in records:
        gate = found.get(r.version_id)
        if gate is None:
            out.append(r)
            continue
        out.append(r.model_copy(update={
            "clean_text": "",
            "facts": {k: v for k, v in (r.facts or {}).items() if k not in TEXT_FACT_KEYS},
            "field_locators": {k: v for k, v in (r.field_locators or {}).items() if k not in TEXT_FACT_KEYS},
            "raw_content": redact_raw(r.raw_content),
            "parse_gate": _gate_mark(gate)}))
    return out


def blocked_path(path: str) -> bool:
    """家底小窗的键路径是不是正文（facts.text 及其下面）。"""
    return any(path == "facts." + k or path.startswith("facts." + k + ".") for k in TEXT_FACT_KEYS)


def summary(conn) -> dict:
    """家底：门的规则和每格（文种 × 通道 × 发布状态）有多少份 PDF 附件。只读。"""
    from clean import attachment_parse

    rows = conn.execute(text("""
        SELECT v.source_id, v.payload->>'title' AS title, d.status, d.parse_method,
               (SELECT p.payload->'facts'->'structured'->>'summary' FROM fabric_attachment_links k
                  JOIN fabric_versions p ON p.version_id=k.parent_version_id
                 WHERE k.attachment_version_id=v.version_id ORDER BY k.created_at LIMIT 1) AS parent_summary,
               (SELECT p.payload->>'title' FROM fabric_attachment_links k
                  JOIN fabric_versions p ON p.version_id=k.parent_version_id
                 WHERE k.attachment_version_id=v.version_id ORDER BY k.created_at LIMIT 1) AS parent_title
        FROM (SELECT DISTINCT ON (version_id) version_id, status, parse_method FROM derived_clean_text
              WHERE processor_version=:pv AND file_ext='.pdf' ORDER BY version_id, attempt DESC) d
        JOIN fabric_versions v ON v.version_id=d.version_id AND v.is_demo=false
    """), {"pv": attachment_parse.PROCESSOR_VERSION}).mappings().all()
    cells: dict = {}
    for r in rows:
        g = decide(doc_kind(r["source_id"], r["title"], r["parent_summary"], r["parent_title"]),
                   channel(r["parse_method"]), r["status"])
        key = (g["doc_kind"], g["channel"])
        cell = cells.setdefault(key, {"doc_kind": g["doc_kind"], "channel": g["channel"],
                                      "过门": 0, "暂缓": 0, "失败": 0, "tables": g["tables"], "reason": None})
        cell[g["status"]] += 1
        if g["status"] != "失败":
            cell["reason"] = g["reason"]
            cell["tables"] = g["tables"]
    for source_id, (kind, chan) in PDF_TEXT_SOURCES.items():
        n = conn.execute(text("SELECT count(*) FROM fabric_versions WHERE source_id=:s AND is_demo=false "
                              "AND replaced_by IS NULL"), {"s": source_id}).scalar_one()
        g = decide(kind, chan, "parsed")
        cells[(kind, g["channel"])] = {"doc_kind": kind, "channel": g["channel"], "过门": n if g["status"] == "过门"
                                       else 0, "暂缓": n if g["status"] == "暂缓" else 0, "失败": 0,
                                       "tables": g["tables"], "reason": g["reason"]}
    return {"rules": RULES_VERSION, "conclusion": "/data/docs/开发线-2号/PDF门/结论.md",
            "meaning": {"过门": "解析正文送知识库、给抽取；表格没过门的表格遮掉",
                        "暂缓": "解析结果不送知识库、不给抽取；原件照常能回看（/versions/{id}/original，原件文件本身）",
                        "失败": "解析没有出正文；原件照常能回看"},
            "cells": sorted(cells.values(), key=lambda c: (c["doc_kind"], c["channel"]))}
