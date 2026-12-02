"""派生正文（V023）的处理与读取。附件解析耗时（MinerU 每份可达分钟级），不放在发布事务里。

process() 一个一个地做：
1. 领一个附件版本（_claim）：当前处理器版本下还没有成功/不支持结果、失败未满 MAX_ATTEMPTS 次、上次失败已过
   retry_after 秒；用 SELECT ... FOR NO KEY UPDATE SKIP LOCKED 锁住这一行，锁一直持有到结果写完，两个进程不会同时
   解析同一版本；进程中断时锁随事务释放，版本留给下一轮；
2. 同 sha256 的文件已有成功结果就复用；否则解析；
3. 在同一事务里写结果，attempt 取下一个号（主键防重复）；
4. 进索引由清洗段负责：附件解析成功后，清洗段给它画像时同一事务入队（store.index_publication）。
整批受 time_budget_seconds 约束，到时不再领新的。
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from sqlalchemy import text

from clean import attachment_parse
from fetch.catalog import ATTACHMENT_SOURCES  # noqa: E402  有附件版本的来源：站点、PubMed 全文、本地导入
from store.record_models import FabricError

MAX_ATTEMPTS = 3

# 港交所公告 PDF 按类别领（M65，产品 12-02 裁定）：类别写在父公告的 structured.summary（文件类型栏，如“公告及通告 - [內幕消息]”，
# 一份公告可挂多个标签，标题过长时被网站截断，所以按标签文字找、不按整串比）。顺序：其他来源（药审中心等）的积压先做完 →
# 年报/中期报告 → 内幕消息、自愿性公告、须予披露的交易；不在这张单里的（翌日披露报表、月报表、股份购回、通函、各类程序性公告……）
# 不领，不占云端额度。要加减类别只改这里。标签是港交所繁体原文。
HKEX_SOURCES = ("hkex", "hkex_reports")
HKEX_TIERS = (
    ("財務報表/環境、社會及管治資料 - [", ("年報", "中期/半年度報告")),  # 第 1 档：年报、中期报告（ESG 单独报告不在内）
    ("公告及通告 - [", ("內幕消息", "須予披露的交易", "其他-業務發展最新情況", "其他-營運業績最新情況", "其他-雜項")),  # 第 2 档
    # 第 3 档（产品 12-02 加）：业绩公告、主要交易、关连交易（含持续关连交易）、海外监管公告（A 股公司在港披露的，标签都以此开头）
    ("公告及通告 - [", ("末期業績", "中期業績", "主要交易", "關連交易", "海外監管公告-")),
)
HKEX_NEVER = ("翌日披露報表", "月報表", "(取消", "(此乃錯誤", "(此文件已經作廢")  # 类别以这些开头的一律不领（股份购回报表、月报表、已作废/取消的）
_SURROGATES = re.compile("[" + chr(0xD800) + "-" + chr(0xDFFF) + "]")


def _scrub(value):
    """解析结果里偶尔带孤立代理字符（云端 JSON 里不成对的转义，如 u+d849），既编不成 UTF-8，库也存不下；
    换成 U+FFFD，免得一个坏字符拖垮整个附件、更不拖垮整个服务。字符串、列表、字典递归处理。"""
    if isinstance(value, str):
        return _SURROGATES.sub(chr(0xFFFD), value)
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    return value


# 通道（lane，12-02 存量清零）：
# - cloud：常驻服务（原来的做法：文字层 → 云端 MinerU），给日常增量；云端已回过“超过 200 页”的不再领（云端做不了，留给 ocr 通道）；
# - text：只用本机读法（PDF 文字层、Word、Excel），要 OCR 的不写结果、跳过（留给 ocr / cloud 通道），几个进程按 --shard 分片并行；
# - ocr：内网自部署 MinerU（单路，见 clean.mineru_local 的全局锁），不走云端；云端那边的失败（超时、超页）不计入它的尝试次数。
LANES = ("cloud", "text", "ocr")


def _pending(lane, fresh):
    """待领条件（SQL 片段，v 是附件版本）：当前处理器版本下没有成功/不支持/不全的结果、上次失败已过 retry_after；
    失败次数：cloud/text 按全部失败算，满 MAX_ATTEMPTS 不再领；ocr 只算自部署 MinerU 自己的失败；
    fresh：从没失败过的（先领这些，反复失败的排后面，不头阻塞）。"""
    out = """NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id=v.version_id AND d.processor_version=:pv
                            AND (d.status<>'failed' OR d.created_at > clock_timestamp() - make_interval(secs => :retry_after)))"""
    if lane == "ocr":  # 只领 PDF：Word、Excel 等走本机读法和云端（常驻服务），不送自部署 MinerU（它会回 4xx）
        out += " AND lower(coalesce(v.payload->'facts'->>'file_ext', '')) = '.pdf'"
        out += """ AND (SELECT count(*) FROM derived_clean_text d WHERE d.version_id=v.version_id AND d.processor_version=:pv
                        AND d.status='failed' AND d.parse_attempts::text LIKE '%"mineru:%') < :max_attempts"""
    else:
        out += """ AND NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id=v.version_id
                                   AND d.processor_version=:pv AND d.attempt>=:max_attempts)"""
    if lane == "cloud":
        out += """ AND NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id=v.version_id
                                   AND d.processor_version=:pv AND d.parse_attempts::text LIKE '%cloud_too_many_pages%')"""
    if fresh:
        out += """ AND NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id=v.version_id
                                   AND d.processor_version=:pv AND d.status='failed')"""
    return out


def _shard_sql(shard):
    """shard=(k, n)：只领 hashtext(版本号) 落在第 k 片的（几个 text 进程并行，不重复读同一份要 OCR 的件）。"""
    return " AND mod(abs(hashtext(v.version_id::text)), :shard_n) = :shard_k" if shard else ""


def _claim(conn, sources, retry_after_seconds, seen, lane="cloud", shard=None):
    """领一个待解析的附件版本并锁住（这一轮已经做过的 seen 不再领）；没有返回 None。
    先领从没失败过的（fresh），再领失败过、到了重试时间的；每一轮里先港交所以外的来源（原来的顺序），再按 HKEX_TIERS 的档次领
    港交所公告。以前第 1 档几十份厚年报反复云端超时，4 个进程一直卡在它们上面，后面几千份文字版 PDF 领不到（12-02）。"""
    others = [s for s in sources if s not in HKEX_SOURCES]
    hk = [s for s in sources if s in HKEX_SOURCES]
    for fresh in (True, False):
        where = _pending(lane, fresh) + _shard_sql(shard)
        row = _claim_plain(conn, others, retry_after_seconds, seen, where, shard) if others else None
        if row is not None:
            return row
        for tier in range(len(HKEX_TIERS)) if hk else ():
            row = _claim_hkex(conn, hk, retry_after_seconds, seen, tier, where, shard)
            if row is not None:
                return row
    return None


def _params(sources, retry_after_seconds, seen, shard, **more):
    return {"pv": attachment_parse.PROCESSOR_VERSION, "sources": list(sources), "max_attempts": MAX_ATTEMPTS,
            "retry_after": retry_after_seconds, "seen": list(seen),
            **({"shard_k": shard[0], "shard_n": shard[1]} if shard else {}), **more}


def _never():
    return "^(" + "|".join(re.escape(n) for n in HKEX_NEVER) + ")"


def core_ids(conn, sources, lane="cloud", *, sample=None, seed=0, retry_after_seconds=3600):
    """待领的核心附件版本号（港交所以外的来源 + 港交所 1–3 档；程序性公告不在内）。sample=N：按种子随机取 N 个（不取“前 N 个”）。"""
    hk = [s for s in sources if s in HKEX_SOURCES]
    others = [s for s in sources if s not in HKEX_SOURCES]
    union = ["SELECT v.version_id FROM fabric_versions v WHERE v.source_id = ANY(:others) "
             "AND v.payload->'facts'->>'role' = 'attachment' AND " + _pending(lane, False)]
    params = _params(others, retry_after_seconds, [], None, others=others, hk=hk, seed=str(seed), never=_never())
    for tier in range(len(HKEX_TIERS)) if hk else ():
        params[f"t{tier}"] = hkex_tier_pattern(tier)
        union.append(
            "SELECT v.version_id FROM fabric_versions v JOIN fabric_attachment_links l ON l.attachment_version_id = v.version_id "
            "JOIN fabric_versions p ON p.version_id = l.parent_version_id WHERE v.source_id = ANY(:hk) "
            "AND v.payload->'facts'->>'role' = 'attachment' "
            f"AND (p.payload->'facts'->'structured'->>'summary') ~ :t{tier} "
            "AND (p.payload->'facts'->'structured'->>'summary') !~ :never AND " + _pending(lane, False))
    query = "SELECT DISTINCT version_id FROM (" + " UNION ".join(union) + ") x"
    if sample:
        query = f"SELECT version_id FROM ({query}) y ORDER BY md5(version_id::text || :seed) LIMIT {int(sample)}"
    return [r[0] for r in conn.execute(text(query), params).all()]


def _claim_listed(conn, versions, seen):
    """领清单里的一个版本（--version、--sample 给的），不看已有结果（重跑 incomplete 用）；锁法同上。"""
    return conn.execute(
        text("""
          SELECT v.version_id, v.source_id, v.is_demo, v.source_record_id, v.payload->'facts' AS facts
          FROM fabric_versions v
          WHERE v.version_id = ANY(:ids) AND v.payload->'facts'->>'role' = 'attachment' AND NOT (v.version_id = ANY(:seen))
          ORDER BY v.published_seq LIMIT 1
          FOR NO KEY UPDATE OF v SKIP LOCKED
        """),
        {"ids": list(versions), "seen": list(seen)},
    ).mappings().first()


def hkex_tier_pattern(tier):
    """第 tier 档（0 起）的类别匹配：前缀 + 任一标签（正则，供 SQL 的 ~ 用）。"""
    prefix, tags = HKEX_TIERS[tier]
    return re.escape(prefix) + "[^]]*(" + "|".join(re.escape(t) for t in tags) + ")"


def _claim_hkex(conn, sources, retry_after_seconds, seen, tier, where=None, shard=None):
    """领一份港交所公告 PDF：父公告的类别在这一档的清单里，且不属于 HKEX_NEVER。待领条件 where 见 _pending。"""
    return conn.execute(
        text("""
          SELECT v.version_id, v.source_id, v.is_demo, v.source_record_id, v.payload->'facts' AS facts
          FROM fabric_versions v
          JOIN fabric_attachment_links l ON l.attachment_version_id = v.version_id
          JOIN fabric_versions p ON p.version_id = l.parent_version_id
          WHERE v.source_id = ANY(:sources) AND v.payload->'facts'->>'role' = 'attachment'
            AND (p.payload->'facts'->'structured'->>'summary') ~ :pattern
            AND (p.payload->'facts'->'structured'->>'summary') !~ :never
            AND NOT (v.version_id = ANY(:seen))
            AND """ + (where or _pending("cloud", False)) + """
          ORDER BY v.published_seq
          LIMIT 1
          FOR NO KEY UPDATE OF v SKIP LOCKED
        """),
        _params(sources, retry_after_seconds, seen, shard, pattern=hkex_tier_pattern(tier), never=_never()),
    ).mappings().first()


def _claim_plain(conn, sources, retry_after_seconds, seen, where=None, shard=None):
    """原来的领法：来源在 sources 里、按发布顺序。待领条件 where 见 _pending。"""
    return conn.execute(
        text("""
          SELECT v.version_id, v.source_id, v.is_demo, v.source_record_id, v.payload->'facts' AS facts
          FROM fabric_versions v
          WHERE v.source_id = ANY(:sources) AND v.payload->'facts'->>'role' = 'attachment'
            AND NOT (v.version_id = ANY(:seen))
            AND """ + (where or _pending("cloud", False)) + """
          ORDER BY v.published_seq
          LIMIT 1
          FOR NO KEY UPDATE OF v SKIP LOCKED
        """),
        _params(sources, retry_after_seconds, seen, shard),
    ).mappings().first()


def _parse(conn, facts, mode=None):
    """同 sha256 的文件已有成功结果就复用（只复用当前处理器版本的；REUSABLE_VERSIONS 现在为空，见 attachment_parse v4），
    否则解析这个文件。"""
    reused = conn.execute(
        text("""
          SELECT d.text, d.parse_method, d.file_ext, d.locator_kind, d.segments, d.parse_attempts, d.error
          FROM derived_clean_text d
          JOIN fabric_versions v ON v.version_id=d.version_id
          WHERE d.processor_version=ANY(:pvs) AND d.status='parsed' AND v.payload->'facts'->>'sha256'=:sha
            AND d.parse_method NOT LIKE '%pypdf_text%'  -- PDF 门：文字层的结果不复用，重读一遍过乱码和宽表检测
          ORDER BY d.processor_version=:pv DESC, d.created_at LIMIT 1
        """),
        {"pv": attachment_parse.PROCESSOR_VERSION, "sha": facts.get("sha256") or "",
         "pvs": [attachment_parse.PROCESSOR_VERSION, *attachment_parse.REUSABLE_VERSIONS]},
    ).mappings().first()
    if reused:
        # 复用的旧结果也过一遍“大文件几乎没字”的判断：扫描件以前记成了只有几个字的 parsed。
        # 原结果的缺字记号（attempts 里的 missing_glyphs、error）照带过来（第三轮审计 D1：以前复用时丢了）
        flags = [a for a in (reused["parse_attempts"] or []) if ":missing_glyphs:" in str(a)]
        error = reused["error"] if str(reused["error"] or "").startswith("missing_glyphs:") else None
        return attachment_parse.without_text_layer(
            {"status": "parsed", "text": reused["text"], "file_ext": reused["file_ext"],
             "parse_method": "reused_same_sha256:" + str(reused["parse_method"]), "error": error,
             "attempts": ["reused_same_sha256", *flags], "segments": reused["segments"],
             "locator_kind": reused["locator_kind"]}, int(facts.get("size") or 0))
    return attachment_parse.parse_file(
        store_path=facts.get("store_path"), sha256=facts.get("sha256"), file_ext=facts.get("file_ext"), mode=mode
    )


def _write(conn, row, result):
    """这次尝试的结果，attempt 取下一个号。"""
    attempt = conn.execute(
        text("SELECT COALESCE(max(attempt),0)+1 FROM derived_clean_text WHERE version_id=:v AND processor_version=:pv"),
        {"v": row["version_id"], "pv": attachment_parse.PROCESSOR_VERSION},
    ).scalar_one()
    result = _scrub(result)
    body = result["text"]
    conn.execute(
        text("""
          INSERT INTO derived_clean_text
            (version_id,processor_version,attempt,source_id,is_demo,source_record_id,status,parse_method,
             parse_attempts,error,file_ext,text,chars,text_sha256,locator_kind,segments)
          VALUES (:v,:pv,:attempt,:source,:demo,:native,:status,:method,CAST(:attempts AS jsonb),:error,
                  :ext,:text,:chars,:sha,:kind,CAST(:segments AS jsonb))
        """),
        {
            "v": row["version_id"],
            "pv": attachment_parse.PROCESSOR_VERSION,
            "attempt": attempt,
            "source": row["source_id"],
            "demo": row["is_demo"],
            "native": row["source_record_id"],
            "status": result["status"],
            "method": result["parse_method"],
            "attempts": json.dumps(result.get("attempts") or []),
            "error": result["error"],
            "ext": result["file_ext"],
            "text": body,
            "chars": len(body),
            "sha": hashlib.sha256(body.encode()).hexdigest(),
            "kind": result.get("locator_kind"),
            "segments": json.dumps(result.get("segments") or [], ensure_ascii=False),
        },
    )


def _failed(exc):
    """处理一个附件时抛了异常：记成 failed，原因只写异常类型，不带正文。"""
    tag = "processing_error:" + type(exc).__name__
    return {"status": "failed", "text": "", "parse_method": None, "error": tag, "file_ext": None,
            "attempts": [tag], "segments": [], "locator_kind": None}


# 各通道用的解析方式（attachment_parse._plan 的 mode）：cloud 照服务环境（DATAFABRIC_MINERU_MODE），text 只用本机读法，ocr 走自部署 MinerU
LANE_MODE = {"cloud": None, "text": "off", "ocr": "local"}


def process(*, batch=20, sources=ATTACHMENT_SOURCES, retry_after_seconds=3600, time_budget_seconds=1800, lane="cloud",
            shard=None, versions=None):
    """解析最多 batch 个待处理附件（或到时间为止）；返回本批各状态计数。解析期间那一行一直锁着（见模块说明）。
    lane 见 LANES；versions 给了就只做这几个版本（不看已有结果）。text 通道只写成功的结果，读不出的（要 OCR 等）不写、
    记 skipped，并打印版本号（needs_ocr）。"""
    from store.records import fabric_engine

    if lane not in LANES:
        raise ValueError("lane")
    engine = fabric_engine()
    began = time.monotonic()
    counts, seen = {"parsed": 0, "failed": 0, "unsupported": 0, "incomplete": 0}, []
    while len(seen) < batch and time.monotonic() - began < time_budget_seconds:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL statement_timeout='30000ms'"))
            if versions is not None:
                row = _claim_listed(conn, versions, seen)
            else:
                row = _claim(conn, sources, retry_after_seconds, seen, lane, shard)
            if row is None:
                break
            seen.append(row["version_id"])
            try:
                result = _parse(conn, row["facts"] or {}, LANE_MODE[lane])
                if result["status"] == "deferred":  # 云端额度/限频、自部署 MinerU 连不上：不写结果、不占尝试次数；这一批停下
                    counts["deferred"] = counts.get("deferred", 0) + 1
                    print(json.dumps({"deferred": row["version_id"], "reason": result.get("error")}, ensure_ascii=False),
                          flush=True)
                    break
                if lane == "text" and result["status"] != "parsed":  # 本机读不出：留给 ocr / cloud 通道，不占尝试次数
                    result = {"status": "skipped"}
                    print(json.dumps({"needs_ocr": row["version_id"]}), flush=True)
                else:
                    with conn.begin_nested():  # 写失败只回滚这一次写，事务还能用来记失败
                        _write(conn, row, result)
            except Exception as exc:  # 一个坏附件只跳过它自己：记成 failed（占一次尝试，满 MAX_ATTEMPTS 次不再领），服务不退出
                result = _failed(exc)
                print(json.dumps({"attachment_skipped": row["version_id"], "reason": result["error"]}, ensure_ascii=False),
                      flush=True)
                if lane == "text":
                    result = {"status": "skipped"}
                else:
                    with conn.begin_nested():
                        _write(conn, row, result)
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return counts


def for_versions(source_id, is_demo, version_ids, mode, cutoff):
    """一页版本的派生正文（当前处理器版本下最新一次尝试），含定位和父版本关系。版本须在本次模式和截止时间下可见。"""
    from store import records

    if not 1 <= len(version_ids) <= 100 or any(not re.fullmatch(r"[0-9a-f]{64}", v) for v in version_ids):
        raise FabricError("query_budget", "一次最多 100 个合法版本号", 422)
    eligible = records._eligibility(mode).replace("first_seen_at", "v.first_seen_at").replace(
        "proof_available_at", "v.proof_available_at"
    )
    with records.fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        records._source(conn, source_id)
        cutoff = records._cutoff(cutoff)
        if cutoff > records._now(conn):
            raise FabricError("future_cutoff", "证据截止时间不能晚于服务器当前时间")
        params = {
            "pv": attachment_parse.PROCESSOR_VERSION,
            "source": source_id,
            "demo": is_demo,
            "ids": list(version_ids),
            "cutoff": cutoff,
        }
        rows = conn.execute(
            text(
                "SELECT DISTINCT ON (d.version_id) d.version_id,d.attempt,d.status,d.parse_method,d.parse_attempts,"
                "d.error,d.file_ext,d.text,d.chars,d.text_sha256,d.processor_version,d.locator_kind,d.segments "
                "FROM derived_clean_text d JOIN fabric_versions v ON v.version_id=d.version_id "
                "WHERE d.processor_version=:pv AND d.source_id=:source AND d.is_demo=:demo "
                "AND d.version_id=ANY(:ids) AND " + eligible + " ORDER BY d.version_id, d.attempt DESC"
            ),
            params,
        ).mappings().all()
        links = conn.execute(
            text(
                "SELECT l.attachment_version_id, l.parent_record_id, l.parent_version_id, l.link_basis "
                "FROM fabric_attachment_links l "
                "LEFT JOIN fabric_versions p ON p.version_id=l.parent_version_id "
                "WHERE l.attachment_version_id=ANY(:ids) AND (l.parent_version_id IS NULL OR ("
                + eligible.replace("v.", "p.")
                + ")) ORDER BY l.created_at"
            ),
            params,
        ).mappings().all()
    out = {v: {"state": "not_visible_or_not_processed"} for v in version_ids}
    for row in rows:
        out[row["version_id"]] = {"state": "processed", **{k: row[k] for k in row if k != "version_id"}}
    for link in links:
        entry = out.get(link["attachment_version_id"])
        if entry and entry.get("state") == "processed":
            entry.setdefault("attachment_of", []).append(
                {k: link[k] for k in ("parent_record_id", "parent_version_id", "link_basis")}
            )
    return {
        "schema_version": "datafabric.derived_text.v2",
        "processor_version": attachment_parse.PROCESSOR_VERSION,
        "source_id": source_id,
        "mode": mode,
        "as_of": cutoff.isoformat(),
        "versions": out,
        "limitations": [
            "派生正文由解析器从原件生成；表格、扫描件的识别可能有误，引用时以原件为准",
            "locator_kind=converted_page 的页码是转换后 PDF 的页码，不是原文件页码；block/sheet 没有页码；"
            "jats_section（PMC 全文 XML）按节路径和 JATS 路径定位，也没有页码；unavailable 表示解析服务没给定位",
            "failed / unsupported / incomplete 表示附件内容没有进入正文（incomplete：解析出来明显不全，不当成功），不表示附件为空",
            "parent_version_id 为空表示父页面的固定版本未知（例如按旧库链接补抓）",
        ],
    }
