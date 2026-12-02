"""一个来源的清洗正文补洗一次：只选“在截止时间之前洗的”版本，用现在的清洗代码重洗，结果追加一行，同一事务里重排检索索引。

用法（默认只数和抽样，不写库；--apply 才写）：
  FABRIC_DB=fabric scripts/fabric.sh run ops/reclean_source.py cde_ctr --before "2026-12-01 13:42:12+00"
  FABRIC_DB=fabric scripts/fabric.sh run ops/reclean_source.py cde_ctr --before "2026-12-01 13:42:12+00" --apply

什么时候用：清洗规则改了、版本号没升（所以清洗段认为“洗过了”不会重洗），又只想补一个来源，不动其余几十万条。
以后加清洗规则应该升 PROCESSOR_VERSION；真要补洗单个来源时用这个。

怎么选：来源下、当前清洗器版本（clean_text.PROCESSOR_VERSION）的最新一次清洗正文，创建时间早于 --before 的版本。
重洗后新行的创建时间晚于 --before，所以中断后再跑一遍自然接着做，已补的不会再选；正文和旧的一模一样的不写。
怎么写：derived_clean_text 追加一行（attempt = 最大值 + 1，处理器版本不变，旧行保留；表是只追加，读取取最新一次）；
同一版本已经有截止时间之后的行（别的进程刚补过）就不再写。
同一事务里：写新的编号行（偏移跟着新正文；旧行是只追加表里改不了的，原样留着，读取时偏移对不上新正文）、
给这批版本重排检索索引（store.index_publication.enqueue_versions：新正文的摘要和已有条目不同就新建一条待办，旧条目由索引服务照常判为被替换）。
没配置索引目标时排索引什么也不做。分批提交（--batch，默认 200 个版本一个事务），中途停掉不丢已提交的批。

不会重算的：画像（derived_profiles）、五维质量分（derived_quality_scores）。它们的主键里没有“第几次”，且表禁止更新，
同一清洗器版本下不能再写第二行；它们记着的字数、更正前的路由留着。预演会数出画像路由有多少条会变。

输出：每批一行 JSON（候选、实写、没变、带联系人标签的前后条数、编号偏移变了几条、画像路由变了几条），
最后一行合计；预演另抽几条（版本号前 12 位、字数前后、联系人标签行数前后），不打印正文。
"""

import argparse
import json
import os
import sys

from sqlalchemy import text

from clean import clean_stage, clean_text, identifiers, profile

# 各来源“联系人行”的识别（和清洗规则同一个正则）；没有登记的来源只数 excluded_by_rule 警告
CONTACT_PATTERNS = {"cde_ctr": clean_text._CTR_CONTACT, "chictr": clean_text._CHICTR_CONTACT}

_CANDIDATES = """
SELECT version_id FROM (
  SELECT DISTINCT ON (version_id) version_id, created_at FROM derived_clean_text
  WHERE source_id=:source AND processor_version=:pv AND version_id>:last
  ORDER BY version_id, attempt DESC) latest
WHERE created_at < CAST(:before AS timestamptz)
  AND (NOT :only_indexed OR EXISTS (SELECT 1 FROM index_publications i
                                    WHERE i.version_id = latest.version_id AND i.state <> 'disabled'))
ORDER BY version_id LIMIT :n
"""
_OLD_TEXTS = """
SELECT DISTINCT ON (version_id) version_id, attempt, text, text_sha256, warnings FROM derived_clean_text
WHERE version_id=ANY(:ids) AND processor_version=:pv ORDER BY version_id, attempt DESC
"""
_OLD_PROFILES = """
SELECT version_id, route, reading_level FROM derived_profiles
WHERE version_id=ANY(:ids) AND processor_version=:prof AND text_processor_version=:pv
"""
_INSERT = """
INSERT INTO derived_clean_text
  (version_id,processor_version,attempt,source_id,is_demo,source_record_id,status,parse_method,
   parse_attempts,error,file_ext,text,chars,text_sha256,locator_kind,segments,language,warnings)
SELECT :v,:pv,(SELECT COALESCE(max(attempt),0)+1 FROM derived_clean_text WHERE version_id=:v AND processor_version=:pv),
       :source,:demo,:native,:status,:method,'[]'::jsonb,:error,NULL,:text,:chars,:sha,:kind,
       CAST(:segments AS jsonb),:lang,CAST(:warnings AS jsonb)
WHERE NOT EXISTS (SELECT 1 FROM derived_clean_text WHERE version_id=:v AND processor_version=:pv
                  AND created_at >= CAST(:before AS timestamptz))
"""
TOTALS = ("candidates", "rewritten", "unchanged", "skipped_attachment", "skipped_missing", "skipped_empty",
          "contact_before", "contact_after", "email_before", "email_after", "phone_before", "phone_after",
          "id_offsets_changed", "profile_route_changed", "index_enqueued")
# 登记平台和去值名单内来源（clean_text.CONTACT_VALUE_SOURCES）正文里的邮箱、电话（和清洗规则同一个正则）：
# 数“有邮箱的版本”“有电话的版本”，不打印值
VALUE_PATTERNS = {"cde_ctr": clean_text._CTR_VALUE}


def contact_lines(source_id, body):
    """正文里有几行是联系人行（清洗规则要删的那种）。"""
    pattern = CONTACT_PATTERNS.get(source_id)
    return sum(1 for line in (body or "").splitlines() if pattern and pattern.match(line.strip()))


def contact_values(source_id, body):
    """正文里有邮箱的话 (1, _)，有电话的话 (_, 1)：只数有没有，没有登记规则的来源是 (0, 0)。"""
    pattern = VALUE_PATTERNS.get(source_id) or (
        clean_text._CONTACT_VALUE if source_id in clean_text.CONTACT_VALUE_SOURCES else None)
    found = [m.group(0) for m in pattern.finditer(body or "")] if pattern else []
    return int(any("@" in v for v in found)), int(any("@" not in v for v in found))


def _id_set(body):
    return sorted((h["kind"], h["value"], h["start"], h["end"]) for h in identifiers.extract(body or ""))


def _plan(conn, ids, source_id):
    """这批版本各自重洗的结果：(要写的行列表, 抽样信息, 计数)。不写库。"""
    counts = dict.fromkeys(TOTALS, 0)
    counts["candidates"] = len(ids)
    old = {r["version_id"]: r for r in conn.execute(text(_OLD_TEXTS), {"ids": ids, "pv": clean_text.PROCESSOR_VERSION}).mappings()}
    rows = {r["version_id"]: dict(r) for r in conn.execute(text(clean_stage._BY_VERSION_IDS_SQL), {"ids": ids}).mappings()}
    old_profiles = {r["version_id"]: r for r in conn.execute(text(_OLD_PROFILES), {
        "ids": ids, "prof": profile.PROCESSOR_VERSION, "pv": clean_text.PROCESSOR_VERSION}).mappings()}
    finals = clean_stage._final_attachment_texts(conn, ids)
    writes, samples = [], []
    for version_id in ids:
        row, previous = rows.get(version_id), old[version_id]
        if row is None:
            counts["skipped_missing"] += 1
            continue
        prepared = _input(row, finals.get(version_id))
        if prepared is None:
            counts["skipped_attachment"] += 1  # 不带公告头的附件：正文就是加工层的结果，不经清洗，不在这里重洗
        else:
            _one(row, prepared, previous, old_profiles.get(version_id), counts, writes, samples)
    return writes, samples, counts


def _input(row, final):
    """(清洗器的输入, 定位基准)；带公告头的附件（nmpa、cde、cde_zdyz，clean_stage.attachment_with_parent）和清洗段
    同样拿加工层的最终解析结果重洗（T1-01：附件里的邮箱、电话）；别的附件是 None。"""
    if (row["facts"] or {}).get("role") != "attachment":
        return clean_stage._cleaner_input(row)
    if row["source_id"] not in clean_stage.ATTACHMENT_HEADER_SOURCES or not final or final["status"] != "parsed" \
            or not final["text"]:
        return None
    return {"title": row.get("title"), "facts": row["facts"], "text": final["text"],
            "method": final.get("parse_method"), "attempts": final.get("parse_attempts")}, "attachment_with_parent"


def _one(row, prepared, previous, old_profile, counts, writes, samples):
    inp, basis = prepared
    made = []
    body, _, warnings, _ = clean_stage._version_text(row, basis, inp, {}, {"cleaned": 0, "reused": 0}, made)
    before, after = contact_lines(row["source_id"], previous["text"]), contact_lines(row["source_id"], body)
    counts["contact_before"] += bool(before)
    counts["contact_after"] += bool(after)
    for name, body_of in (("before", previous["text"]), ("after", body)):
        email, phone = contact_values(row["source_id"], body_of)
        counts["email_" + name] += email
        counts["phone_" + name] += phone
    if not body:
        counts["skipped_empty"] += 1  # 重洗出空正文：不拿它顶掉旧的，留给人看
    elif made[0]["sha"] == previous["text_sha256"]:
        counts["unchanged"] += 1
    else:
        counts["rewritten"] += 1
        found = identifiers.extract(body)
        counts["id_offsets_changed"] += _id_set(previous["text"]) != _id_set(body)
        route = profile.profile(source_id=row["source_id"], chars=len(body), warnings=warnings, identifiers=found,
                                text=body, role=(row["facts"] or {}).get("role"))["route"]
        counts["profile_route_changed"] += bool(old_profile) and old_profile["route"] != route
        writes.append((made[0], found))
        samples.append({"version": row["version_id"][:12], "chars": [len(previous["text"]), len(body)],
                        "contact_lines": [before, after], "warnings": [w for w in warnings if w.startswith("excluded")]})


def _write(conn, writes, before):
    """追加新行和新编号行，排检索索引；返回 (实际写入几行, 排了几条索引待办)。"""
    from store.index_publication import enqueue_versions

    done = []
    for made, found in writes:
        if conn.execute(text(_INSERT), {**made, "before": before}).rowcount:
            done.append(made["v"])
            for hit in found:
                conn.execute(text(clean_stage.INSERT_IDENTIFIERS), {
                    "v": made["v"], "pv": identifiers.PROCESSOR_VERSION, "tpv": clean_text.PROCESSOR_VERSION,
                    "kind": hit["kind"], "value": hit["value"], "s": hit["start"], "e": hit["end"]})
    return len(done), enqueue_versions(conn, done) if done else 0


def run(source_id, before, *, apply, batch, limit, sample, out=print, only_indexed=False):
    """一批一批做；返回合计。预演整个在只读事务里。only_indexed：只补洗进了送库待办（没撤下的）那些版本。"""
    from store.records import fabric_engine

    engine, totals, last, seen, shown = fabric_engine(), dict.fromkeys(TOTALS, 0), "", 0, []
    while limit is None or seen < limit:
        n = batch if limit is None else min(batch, limit - seen)
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL statement_timeout='120000ms'"))
            if not apply:
                conn.execute(text("SET TRANSACTION READ ONLY"))
            ids = list(conn.execute(text(_CANDIDATES), {"source": source_id, "pv": clean_text.PROCESSOR_VERSION,
                                                        "last": last, "before": before, "n": n,
                                                        "only_indexed": only_indexed}).scalars())
            if not ids:
                break
            writes, samples, counts = _plan(conn, ids, source_id)
            if apply:
                counts["rewritten"], counts["index_enqueued"] = _write(conn, writes, before)
        last, seen = ids[-1], seen + len(ids)
        shown += samples[:max(0, sample - len(shown))]
        for key in TOTALS:
            totals[key] += counts[key]
        out(json.dumps({"batch": {k: v for k, v in counts.items()}, "applied": apply}, ensure_ascii=False))
    return {"source": source_id, "before": before, "applied": apply, "totals": totals, "sample": shown}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("source_id")
    parser.add_argument("--before", required=True, help="只重洗最新清洗正文创建于此时间之前的版本，如 '2026-12-01 13:42:12+00'")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="默认：只数和抽样，不写库")
    mode.add_argument("--apply", action="store_true", help="真写（要显式 FABRIC_DB=fabric 或 fabric_check）")
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--limit", type=int, default=None, help="最多处理几个版本（先小批试跑）")
    parser.add_argument("--sample", type=int, default=5, help="预演抽几条")
    parser.add_argument("--only-indexed", action="store_true",
                        help="只补洗进了送库待办的版本（clinicaltrials 这种几十万条、只送一部分的来源用）")
    args = parser.parse_args(argv)
    if args.apply and os.environ.get("FABRIC_DB") not in ("fabric", "fabric_check"):
        sys.exit("--apply 要显式给 FABRIC_DB=fabric（或 fabric_check），不写默认库")
    result = run(args.source_id, args.before, apply=args.apply, batch=args.batch, limit=args.limit, sample=args.sample,
                 only_indexed=args.only_indexed)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
