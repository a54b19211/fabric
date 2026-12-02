"""PDF 门修复上线后，对已经标 parsed 的 pypdf_text 结果按新检测重判（主人 12-03 修复要求）：
局部乱码（clean.garble，哪怕一行）、没有字码映射的缺字、宽框线表、无竖线多列数字表 → 文字层的结果不收。

默认只预演（不写库）：逐份重读原件，列出哪些会被拒收、原因，按文种 × 通道计数，写到 --out。
--apply 才写库：只追加——给被拒收的版本追加一次尝试（status=failed，error=pdfgate_rejected:<原因>，不带正文），
读的地方都取最后一次尝试，所以这些版本不再算解析成功；原来那条 parsed 留着可查。写库须项目经理或主人点头后执行。
先随机小批：--sample N --seed S。

  FABRIC_DB=fabric scripts/fabric.sh run ops/pdfgate_rejudge.py --out /data/tmp/x.jsonl [--sample 200 --seed 1203] [--procs 8]
  FABRIC_DB=fabric scripts/fabric.sh run ops/pdfgate_rejudge.py --apply --from /data/tmp/x.jsonl   # 照预演清单追加
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing
import random
import shutil
import tempfile
from pathlib import Path

from sqlalchemy import text

_ROWS = """
SELECT d.version_id, d.source_id, d.is_demo, d.source_record_id, d.parse_method, d.attempt,
       v.payload->'facts'->>'store_path' AS store_path, v.payload->>'title' AS title,
       (SELECT p.payload->'facts'->'structured'->>'summary' FROM fabric_attachment_links k
          JOIN fabric_versions p ON p.version_id=k.parent_version_id
         WHERE k.attachment_version_id=d.version_id ORDER BY k.created_at LIMIT 1) AS parent_summary,
       (SELECT p.payload->>'title' FROM fabric_attachment_links k
          JOIN fabric_versions p ON p.version_id=k.parent_version_id
         WHERE k.attachment_version_id=d.version_id ORDER BY k.created_at LIMIT 1) AS parent_title
FROM (SELECT DISTINCT ON (version_id) * FROM derived_clean_text
      WHERE processor_version=:pv AND file_ext='.pdf' ORDER BY version_id, attempt DESC) d
JOIN fabric_versions v ON v.version_id=d.version_id
WHERE d.status='parsed' AND d.parse_method LIKE '%pypdf_text%'
"""


def judge(row):
    """一份：用新检测重读原件的文字层，返回 (版本号, 拒收原因或 None)。读不出原件记 original_unreadable。"""
    from clean import attachment_parse

    path = Path(row["store_path"] or "")
    if not path.is_file():
        return row["version_id"], "original_missing"
    with tempfile.TemporaryDirectory(prefix="pdfgate-") as work:
        copy = Path(work) / "original.pdf"
        shutil.copyfile(path, copy)
        try:
            answer = attachment_parse._pdf_text_layer(str(copy))
        except Exception as exc:  # noqa: BLE001
            return row["version_id"], "original_unreadable:" + type(exc).__name__
    if answer.get("success"):
        bad = attachment_parse._garbled(answer.get("markdown") or "")
        return row["version_id"], bad
    return row["version_id"], str(answer.get("error"))


def preview(args):
    from clean import attachment_parse, parse_gate
    from store.records import fabric_engine

    with fabric_engine().begin() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = [dict(r) for r in conn.execute(text(_ROWS), {"pv": attachment_parse.PROCESSOR_VERSION}).mappings()]
    rows.sort(key=lambda r: r["version_id"])
    if args.sample:
        rows = random.Random(args.seed).sample(rows, min(args.sample, len(rows)))
    with multiprocessing.Pool(args.procs) as pool:
        verdicts = dict(pool.imap_unordered(judge, rows, chunksize=4))
    counts = collections.defaultdict(collections.Counter)
    with open(args.out, "w", encoding="utf-8") as out:
        for r in rows:
            reason = verdicts.get(r["version_id"])
            cell = parse_gate.doc_kind(r["source_id"], r["title"], r["parent_summary"], r["parent_title"])
            counts[cell]["total"] += 1
            if reason:
                counts[cell]["rejected"] += 1
                counts[cell][reason.split(":")[0]] += 1
            out.write(json.dumps({**{k: r[k] for k in ("version_id", "source_id", "is_demo", "source_record_id",
                                                        "parse_method", "attempt")},
                                  "doc_kind": cell, "reject": reason}, ensure_ascii=False) + "\n")
    for cell, c in sorted(counts.items()):
        print(cell, dict(c))


def apply(args):
    from clean import attachment_parse
    from store.records import fabric_engine

    todo = [json.loads(line) for line in open(getattr(args, "from"), encoding="utf-8")]
    todo = [t for t in todo if t.get("reject")]
    written = 0
    with fabric_engine().begin() as conn:
        for t in todo:
            # 只在"最后一次仍是那条 parsed"时追加（预演之后又被重新解析过的不动）
            last = conn.execute(text(
                "SELECT attempt, status FROM derived_clean_text WHERE version_id=:v AND processor_version=:pv "
                "ORDER BY attempt DESC LIMIT 1"), {"v": t["version_id"], "pv": attachment_parse.PROCESSOR_VERSION}).first()
            if last is None or last[1] != "parsed" or last[0] != t["attempt"]:
                continue
            conn.execute(text("""
                INSERT INTO derived_clean_text
                  (version_id,processor_version,attempt,source_id,is_demo,source_record_id,status,parse_method,
                   parse_attempts,error,file_ext,text,chars,text_sha256,locator_kind,segments)
                VALUES (:v,:pv,:a,:s,:demo,:native,'failed','pypdf_text',CAST(:attempts AS jsonb),:error,'.pdf','',0,
                        :sha,NULL,'[]'::jsonb)
            """), {"v": t["version_id"], "pv": attachment_parse.PROCESSOR_VERSION, "a": last[0] + 1,
                   "s": t["source_id"], "demo": t["is_demo"], "native": t["source_record_id"],
                   "attempts": json.dumps(["pdfgate_rejudge:" + t["reject"]]), "error": "pdfgate_rejected:" + t["reject"],
                   "sha": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"})
            written += 1
    print("appended", written, "of", len(todo))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out")
    parser.add_argument("--sample", type=int)
    parser.add_argument("--seed", type=int, default=1203)
    parser.add_argument("--procs", type=int, default=8)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--from")
    args = parser.parse_args()
    if args.apply:
        apply(args)
    else:
        preview(args)


if __name__ == "__main__":
    main()
