"""资料库：存版本、记采集任务、按模式和截止时间读版本。

存（finish_fetch 抓取 / import_archive 导入 → _publish，一个事务）：
  每条原件先投影（fetch/projection.py · project_record：标题、正文、事实字段，纯函数），再算一个内容指纹
  fingerprint(source_id, raw)，和这条记录当前版本（replaced_by 为空的那个）的指纹比：
  相同 → 不存，记"没变"；不同 → 插一个新版本（来源的 published_seq + 1），旧版本的 replaced_by 指向新版本。
  原件只追加：已存的版本只会被补上 fingerprint、replaced_by 两列，别的不改不删。A→B→A 是第三个版本。
  临床登记的逐字段差分不在这里算：清洗时（clean/clean_stage.py）和上一版（replaced_by 指向它的那个）比。
读（list_records、read_version、list_changes、visible_versions）：
  current / operational_replay 模式看 first_seen_at <= cutoff；public_history_reconstruction 看 proof_available_at
  （档案导入时声明的公开可见时间）。一条记录在截止时间下可见的版本按 _LATEST 排第一的那个。

表：fabric_sources（来源，read_enabled 关掉就不可读）、fabric_runs（采集/导入任务）、fabric_versions（版本）、
fabric_version_rank（排序用的派生键）、fabric_attachment_links（附件属于哪个父页面版本）。

依赖方向：抓（fetch/）、洗（clean/）调用这里；这里不调读取和清洗，只用不连库、不联网的来源目录（fetch/catalog.py）、
投影（fetch/projection.py）和数据形状（store/record_models.py）。唯一的例外是按旧编号读 legacy 版本时查迁移别名
（fetch/legacy_migration.py · alias，旧文档迁移，见那个文件）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from functools import lru_cache

from sqlalchemy import text

from fetch.projection import project_record
from store.dsn_safe import safe_create_engine
from store.record_models import (
    MAX_RESPONSE_BYTES,
    ArchiveImport,
    AvailabilityProof,
    FabricError,
    FetchRequest,
    RecordCollection,
    RunView,
    VersionRecord,
    canonical,
    sha256,
    utc,
)
from store.timestamps import parse_timestamp


@lru_cache(maxsize=2)
def _engine(url):
    return safe_create_engine(url, pool_size=3, max_overflow=2, pool_pre_ping=True, connect_args={"connect_timeout": 5})


def fabric_engine():
    # 不回退到别的数据库地址：没配就报错，免得工作树误连现役库
    url = os.environ.get("DATAFABRIC_DATABASE_URL", "")
    if not url:
        raise FabricError("fabric_not_configured", "资料库尚未配置", 503)
    return _engine(url)


def disk_status():
    """原件（附件文件、网页 HTML）落盘的那块磁盘还剩多少。低于下限（low）时定时刷新不建新的采集任务，图发布也不复制新原件。
    看哪块盘：DATAFABRIC_PUBLICATION_DISK_PATH（默认当前目录）；下限：DATAFABRIC_PUBLICATION_MIN_FREE_BYTES（默认 15 GB）。
    两个变量名是图发布那边沿用下来的。"""
    path = os.environ.get("DATAFABRIC_PUBLICATION_DISK_PATH", ".")
    try:
        minimum = int(os.environ.get("DATAFABRIC_PUBLICATION_MIN_FREE_BYTES", str(15 * 1024**3)))
        if minimum < 0:
            raise ValueError()
        free = shutil.disk_usage(path).free
    except (ValueError, OSError):
        raise FabricError("disk_unknown", "看不到磁盘余量（DATAFABRIC_PUBLICATION_DISK_PATH）：暂停新的采集", 503) from None
    return {"free_bytes": free, "minimum_free_bytes": minimum, "low": free < minimum}


def _now(conn):
    return conn.execute(text("SELECT clock_timestamp()")).scalar_one()


def _source(conn, source_id, *, lock=False):
    """来源那一行；不存在或 read_enabled 关了就不可读（403）。lock：存版本时锁住来源行，同来源的存版本排队
    （FOR NO KEY UPDATE：只改 published_seq，不挡插版本时外键要的锁）。"""
    row = conn.execute(
        text("SELECT * FROM fabric_sources WHERE source_id=:id" + (" FOR NO KEY UPDATE" if lock else "")),
        {"id": source_id},
    ).mappings().first()
    if row is None or row["read_enabled"] is not True:
        raise FabricError("source_not_available", "该来源当前不可读取", 403)
    return row


def sources_receipt():
    """GET /api/fabric/sources：可读的来源和已退役的来源，各带名称和雷达读的几项能力（store/source_listing.py）。"""
    from store import source_listing

    with fabric_engine().begin() as conn:
        rows = list(conn.execute(text(
            "SELECT source_id, read_enabled, catalog, published_seq FROM fabric_sources ORDER BY source_id")).mappings())
    return source_listing.listing(rows)


# ---- 内容指纹 -------------------------------------------------------------------------------------------

# 来源每次响应都会改写、但不说明记录变了的字段：ClinicalTrials 给每条登记盖上数据快照日期
VOLATILE_FIELDS = {"clinicaltrials": [("derivedSection", "miscInfoModule", "versionHolder")]}
# 原件里每次都可能不一样、但不说明内容变了的键，按原件的 role 列：
# - 网页抓取（web_capture）保存了当时的 HTML，HTML 每次都不一样（随机 id、每次新的下载路径）：比较的是解析出的标题、
#   正文和附件清单，HTML 里解析没读到的变动不算新版本；
# - 附件（attachment）的 store_path 是本机落盘路径，换一台机器、换一个数据目录就变；文件本身看 sha256。
UNCOMPARED_KEYS = {"web_capture": ("html", "html_sha256", "html_store_path"), "attachment": ("store_path",)}
# 同一个值来源有两种写法、两次读取之间来回换的：比较前改写成一种。
# WHO 公告里指向媒体文件的链接，有时是真实路径，有时是内容系统没解析出路径时的全零占位
# （https://cdn.who.int/media/00000000-0000-0000-0000-000000000000?sfvrsn=…），LastModified 不变，两种写法的 sfvrsn
# （媒体文件的版本号）相同：这类链接只比 sfvrsn。2024-DON503 因此来回出了 14 个版本（2026-10-23 至 11-15）。
REWRITTEN = {"who_don": (re.compile(r'https://cdn\.who\.int/media/[^\s"\\?<>]*\?sfvrsn=([0-9A-Za-z_]+)'),
                         r"https://cdn.who.int/media/?sfvrsn=\1")}
# PubMed EFetch 每次给的 <History> 里各个 <PubMedPubDate> 顺序不固定（2026-11-19 一天 111 个“新版本”只差这个）：
# 比较前按原文排序
_PUBMED_HISTORY = re.compile(r"<History>(.*?)</History>", re.S)
_PUBMED_DATE = re.compile(r"<PubMedPubDate\b.*?</PubMedPubDate>", re.S)
# ClinicalTrials.gov 自动给一部分登记挂上 NIH 类型的次要编号，编号只是一个年份（如 2025，链接 reporter.nih.gov/
# quickSearch/2025），隔几天出现、消失一次，登记方没改、LastUpdatePostDate 不变（2026-11-19 一天约 100 个“新版本”）
_YEAR_ONLY = re.compile(r"\d{4}")


def _sorted_history(match) -> str:
    return "<History>" + "".join(sorted(_PUBMED_DATE.findall(match.group(1)))) + "</History>"


def _drop_ct_year_ids(data) -> None:
    module = (data.get("protocolSection") or {}).get("identificationModule")
    ids = module.get("secondaryIdInfos") if isinstance(module, dict) else None
    if isinstance(ids, list):
        module["secondaryIdInfos"] = [x for x in ids if not (
            isinstance(x, dict) and x.get("type") == "NIH" and _YEAR_ONLY.fullmatch(str(x.get("id", ""))))]


def normalized_raw(source_id: str, raw: str) -> str:
    """比较两份原件用的文本：JSON 原件去掉上面两类字段后按键排序重新写出（Europe PMC 同一条记录每次返回的键顺序
    不同，曾让 8444 条记录出了 23927 个版本），再把 REWRITTEN 里的写法统一；不是 JSON 的原件（PubMed XML）是原文，
    只把 <History> 里的日期排好序。规则改了以后，已存的指纹不用重算：存版本时指纹对不上会按原件再算一次（_same）。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return _PUBMED_HISTORY.sub(_sorted_history, raw) if source_id == "pubmed" and isinstance(raw, str) else raw
    if isinstance(data, dict) and source_id == "clinicaltrials":
        _drop_ct_year_ids(data)
    if isinstance(data, dict):
        for key in UNCOMPARED_KEYS.get(data.get("role"), ()):
            data.pop(key, None)
        for *path, last in VOLATILE_FIELDS.get(source_id, ()):
            node = data
            for key in path:
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, dict):
                node.pop(last, None)
    normalized = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if source_id in REWRITTEN:
        pattern, replacement = REWRITTEN[source_id]
        normalized = pattern.sub(replacement, normalized)
    return normalized


def fingerprint(source_id: str, raw: str) -> str:
    """原件的内容指纹：同一条记录两次读到的原件指纹相同，就是没变。"""
    return sha256(normalized_raw(source_id, raw))


# ---- 存版本 ---------------------------------------------------------------------------------------------


def _role(projected) -> str:
    """版本的身份：来源自己的记录（source_record），或 legacy 迁入的（migrated_record）。两类各比各的当前版本，
    迁入的旧内容不会顶掉来源自己的现版。"""
    return (projected.get("facts") or {}).get("publication_role") or "source_record"


def _current(conn, source_id, is_demo, record_id, role="source_record"):
    """这条记录现在的版本（replaced_by 为空的那个，最多一个）：version_id、fingerprint；没有指纹的老版本另带原件。
    role 是要比的身份：现版不是这个身份（例如来源自己抓到时现版是迁入的），就当没有现版，新原件存成新版本。"""
    return conn.execute(text(
        "SELECT version_id, fingerprint, CASE WHEN fingerprint IS NULL THEN payload->>'raw_content' END AS raw_content "
        "FROM fabric_versions "
        "WHERE source_id=:source AND is_demo=:demo AND source_record_id=:record AND replaced_by IS NULL "
        "AND COALESCE(payload->'facts'->>'publication_role','source_record')=:role "
        "ORDER BY published_seq DESC LIMIT 1"),
        {"source": source_id, "demo": is_demo, "record": record_id, "role": role},
    ).mappings().first()


def _fingerprint_of(source_id, current) -> str:
    # 加指纹列以前存的版本没有指纹（ops/backfill_fingerprint.py 补）：没补的当场按原件算
    return current["fingerprint"] or fingerprint(source_id, current["raw_content"])


def _same(conn, source_id, current, fp) -> bool:
    """当前版本和新原件（指纹 fp）一样吗。存下的指纹是当时的规则算的：对不上时按现在的规则从当前版本的原件再算一次，
    规则改了（normalized_raw）不用先重算整个来源的指纹；只有真的变了的条目多读一次原件。"""
    if current is None:
        return False
    if _fingerprint_of(source_id, current) == fp:
        return True
    raw = current["raw_content"] or conn.execute(text(
        "SELECT payload->>'raw_content' FROM fabric_versions WHERE version_id=:id"), {"id": current["version_id"]}).scalar()
    return fingerprint(source_id, raw) == fp


def stored_unchanged(source_id, item) -> bool:
    """增量读取用（fetch/transport.py 的 Budget.known）：这条原件库里已经有了、而且没变？"""
    with fabric_engine().begin() as conn:
        current = _current(conn, source_id, False, item.source_record_id)
        return _same(conn, source_id, current, fingerprint(source_id, item.raw_content))


def _publish(conn, run, prepared, now, coverage, *, error=None, available_at=None, entry=None):
    """把一次运行读到的原件存成版本（调用方的事务里），然后结束这次运行。prepared：[(原件, 投影)]。
    available_at：档案导入声明的公开可见时间（只给 public_history_reconstruction 模式用）。
    entry：这次读取的入口，写进每个新版本的 payload.entry（档案导入没有入口）。
    一条记录（来源、是否演示、记录号）任何时刻只有一个现行版本（V056 的唯一索引兜底）：来源自己的版本优先；
    旧库迁入的版本遇到来源自己的现版，生来就不是现行版本（replaced_by 在写入时就指向那个现版）。"""
    source_id, is_demo = run["source_id"], run["is_demo"]
    seq = _source(conn, source_id, lock=True)["published_seq"]
    version_ids, new_ids = [], []
    for item, projected in prepared:
        fp = fingerprint(source_id, item.raw_content)
        role = _role(projected)
        current = _current(conn, source_id, is_demo, item.source_record_id, role)
        if _same(conn, source_id, current, fp):
            version_ids.append(current["version_id"])  # 没变：不存
            continue
        native = None if role == "source_record" else             _current(conn, source_id, is_demo, item.source_record_id, "source_record")
        seq += 1
        version_id = sha256(f"{source_id}|{item.source_record_id}|{fp}|{seq}")
        if native is None:
            _retire_current(conn, source_id, is_demo, item.source_record_id, version_id)
        _insert_version(conn, run, item, projected, version_id, fp, seq, now, available_at,
                        replaced_by=native["version_id"] if native else None, entry=entry)
        version_ids.append(version_id)
        new_ids.append(version_id)
    _link_attachments(conn, run, prepared, version_ids)
    _retire_unlisted_attachments(conn, source_id, is_demo, prepared, version_ids)
    _retire_mirrors(conn, source_id, is_demo, prepared, version_ids)
    conn.execute(text("UPDATE fabric_sources SET published_seq=:seq WHERE source_id=:id"),
                 {"seq": seq, "id": source_id})
    _close_run(conn, run, version_ids, new_ids, coverage, error, now)


def _retire_current(conn, source_id, is_demo, record_id, version_id):
    """新版本 version_id 要成为这条记录的现行版本：先把这条记录所有现行版本（不论来源自己的还是迁入的）的
    replaced_by 指向它，再写入新版本，唯一索引才不冲突。只补 replaced_by，不删不改原件。"""
    conn.execute(text(
        "UPDATE fabric_versions SET replaced_by=:new WHERE source_id=:source AND is_demo=:demo "
        "AND source_record_id=:record AND replaced_by IS NULL"),
        {"new": version_id, "source": source_id, "demo": is_demo, "record": record_id})


def _retire_unlisted_attachments(conn, source_id, is_demo, prepared, version_ids):
    """网页（web_capture）现在列出的附件以外、挂在这一页下面的现行附件记录：页面已经不再列它（站点换了文件、
    以前收进来的隐藏下载按钮），不再是现行版本，replaced_by 指向不再列它的这个页面版本（第二轮审计：同一页下
    新旧两份附件都现行）。只补 replaced_by，不删原件。"""
    for (item, projected), version_id in zip(prepared, version_ids):
        if (projected.get("facts") or {}).get("role") != "web_capture":
            continue
        try:
            listed = {a.get("record_id") for a in json.loads(item.raw_content).get("attachments") or []}
        except (TypeError, ValueError, AttributeError):
            continue
        prefix = item.source_record_id + "#attachment"
        for (stale,) in conn.execute(text(
                "SELECT source_record_id FROM fabric_versions WHERE source_id=:source AND is_demo=:demo "
                "AND source_record_id>=:lo AND source_record_id<:hi AND replaced_by IS NULL"),
                {"source": source_id, "demo": is_demo, "lo": prefix, "hi": prefix[:-1] + "u"}).all():
            if stale not in listed:
                conn.execute(text(
                    "UPDATE fabric_versions SET replaced_by=:page WHERE source_id=:source AND is_demo=:demo "
                    "AND source_record_id=:record AND replaced_by IS NULL"),
                    {"page": version_id, "source": source_id, "demo": is_demo, "record": stale})


# 网页记录号末尾的文章编号（NMPA 详情页文件名里的时间戳：/xxgk/…/20201229164649143.html）
_ARTICLE_FILE = re.compile(r"/(\d{12,})\.html$")


def _retire_mirrors(conn, source_id, is_demo, prepared, version_ids):
    """同一篇文章的另一个地址（NMPA /yaopin/ypggtg/<编号>.html 镜像，旧库迁来的）还有现行记录：来源自己读到这一篇的
    网页版本（web_capture）以后，镜像地址的现行版本（页面和它的附件）退出现行，replaced_by 指向这个页面版本
    （第三轮审计页面 D1：只补 replaced_by，不删原件）。按文章编号找，只看记录号以“/<编号>.html”结尾的和它的附件。"""
    for (item, projected), version_id in zip(prepared, version_ids):
        found = _ARTICLE_FILE.search(item.source_record_id)
        if (projected.get("facts") or {}).get("role") != "web_capture" or _role(projected) != "source_record" \
                or not found:
            continue
        conn.execute(text(
            "UPDATE fabric_versions SET replaced_by=:page WHERE source_id=:source AND is_demo=:demo "
            "AND replaced_by IS NULL AND source_record_id LIKE :pattern "
            "AND split_part(source_record_id, '#', 1) <> :record "
            "AND split_part(source_record_id, '#', 1) LIKE :tail"),
            {"page": version_id, "source": source_id, "demo": is_demo, "record": item.source_record_id,
             "pattern": "%/" + found.group(1) + ".html%", "tail": "%/" + found.group(1) + ".html"})


def _insert_version(conn, run, item, projected, version_id, fp, seq, now, available_at, *, replaced_by=None,
                    entry=None):
    proof = AvailabilityProof(kind="declared_archive", available_at=available_at) if available_at else \
        AvailabilityProof(kind="unverified")
    payload = VersionRecord(
        source_id=run["source_id"], source_record_id=item.source_record_id, version_id=version_id,
        is_demo=run["is_demo"], raw_content=item.raw_content, raw_media_type=item.raw_media_type,
        raw_sha256=sha256(item.raw_content), first_seen_at=now, received_at=now, availability_proof=proof,
        published_seq=seq, entry=entry, **projected,
    )
    conn.execute(text("""
        INSERT INTO fabric_versions (version_id,source_id,is_demo,source_record_id,record_kind,first_seen_at,
          received_at,proof_available_at,published_seq,fingerprint,replaced_by,payload)
        VALUES (:id,:source,:demo,:record,:kind,:now,:now,:proof,:seq,:fp,:replaced,CAST(:payload AS jsonb))"""),
        {"id": version_id, "source": run["source_id"], "demo": run["is_demo"], "record": item.source_record_id,
         "kind": item.record_kind, "now": now, "proof": available_at.upper_bound() if available_at else None,
         "seq": seq, "fp": fp, "replaced": replaced_by,
         "payload": payload.model_dump_json(exclude={"parse_gate"})})  # parse_gate 只在读出时现算，不存
    conn.execute(text(_DERIVE + " FROM fabric_versions WHERE version_id=:id"), {"id": version_id})


def _link_attachments(conn, run, prepared, version_ids):
    """附件版本 → 它的父页面版本。父页面在同一次读取里就记下它这次的版本；不在（例如只补抓了附件）就记父版本
    未知，不猜。同一组关系只记一次。"""
    by_record = {item.source_record_id: version for (item, _), version in zip(prepared, version_ids)}
    for (item, projected), version in zip(prepared, version_ids):
        facts = projected.get("facts") or {}
        if facts.get("role") != "attachment" or not facts.get("parent_record_id"):
            continue
        parent_version = by_record.get(facts["parent_record_id"])
        conn.execute(text("""
          INSERT INTO fabric_attachment_links (attachment_version_id,parent_record_id,parent_version_id,link_basis,run_id)
          SELECT :a,:p,CAST(:pv AS text),:basis,:run WHERE NOT EXISTS (SELECT 1 FROM fabric_attachment_links
            WHERE attachment_version_id=:a AND parent_record_id=:p AND COALESCE(parent_version_id,'')=COALESCE(CAST(:pv AS text),''))"""),
            {"a": version, "p": facts["parent_record_id"], "pv": parent_version, "run": run["id"],
             "basis": "same_run_parent_version" if parent_version else "parent_version_unknown"})


# 因为条数、页数或时间用完而停下的读取：来源没读完，状态记 partial
_LIMIT_STOPS = ("page_budget", "record_budget", "deadline", "daily_quota")  # daily_quota：openFDA 今天的请求数用完，明天接着读


def _stuck(run, coverage, new_ids):
    """卡住了：这一段读完，续读位置和读之前一样（没有前进），又一个新版本都没读到（没变的版本不算）。返回错误（code no_progress），
    没卡住返回 None。fetch.source_refresh 里的 source_watch_no_progress 看的是同一件事（位置没有前进），那里只看位置。"""
    request = run.get("request_payload") or {}
    before = (request.get("continuation") or {}).get("cursor")
    after = (coverage.get("next_continuation") or {}).get("cursor")
    if run["kind"] != "fetch" or not before or before != after or new_ids or coverage.get("stop_reason") == "daily_quota":
        return None  # 今天的请求数用完而没前进，不是卡住：明天从同一个位置接着读
    return {"code": "no_progress",
            "message": f"这一段的条数额度是 {request.get('max_records')}，续读位置没有前进，也没读到新版本；"
                       "把条数额度调大（ops/read_leg.py 的 --records，定时计划的 records）"}


def _close_run(conn, run, version_ids, new_ids, coverage, error, now):
    error = error or _stuck(run, coverage, new_ids)
    state = "partial" if error and version_ids else "failed" if error else "completed"
    if error and error.get("code") == "no_progress":
        state = "failed"  # 卡住的一段记失败，不管它读到了几个没变的版本
    if run["kind"] == "fetch" and not error and coverage.get("stop_reason") in _LIMIT_STOPS:
        state = "partial"
    coverage = {**coverage, "new_version_count": len(new_ids), "same_version_count": len(version_ids) - len(new_ids),
                "adopted_count": len(version_ids)}
    if "backfill" in coverage:  # 回填（ops/who_backfill.py）新存的版本是背景材料，不是新动态
        coverage["backfill"] = {**coverage["backfill"], "background_version_ids": new_ids}
    conn.execute(text("""
        UPDATE fabric_runs SET state=:state, completed_at=:now, version_ids=CAST(:ids AS jsonb),
          coverage=CAST(:coverage AS jsonb), error=CAST(:error AS jsonb) WHERE id=:id AND attempt=:attempt"""),
        {"state": state, "now": now, "ids": canonical(version_ids), "coverage": canonical(coverage),
         "error": canonical(error), "id": run["id"], "attempt": run["attempt"]})


def background_version_ids(conn) -> list[str]:
    """回填运行新存的版本（背景材料）。"""
    return [r[0] for r in conn.execute(text(
        "SELECT DISTINCT jsonb_array_elements_text(coverage->'backfill'->'background_version_ids') FROM fabric_runs "
        "WHERE jsonb_typeof(coverage->'backfill'->'background_version_ids') = 'array'"))]


# ---- 运行：采集任务和导入 ----------------------------------------------------------------------------------


def _view(row):
    values = {key: row[key] for key in RunView.model_fields if key in row}
    return RunView(**{**values, "id": str(row["id"])})


def _run(conn, run_id, *, lock=False):
    row = conn.execute(text("SELECT * FROM fabric_runs WHERE id=:id" + (" FOR UPDATE" if lock else "")),
                       {"id": run_id}).mappings().first()
    if row is None:
        raise FabricError("run_not_found", "任务不存在", 404)
    return row


def read_run(run_id):
    with fabric_engine().begin() as conn:
        row = _run(conn, run_id)
        _source(conn, row["source_id"])
        return _view(row)


def _new_run(conn, source_id, is_demo, kind, body, key, scope):
    """新建一次运行，状态 queued。带了幂等键而且这个键用过：返回原来那次（fresh=False），不再建。"""
    _source(conn, source_id)
    key = key or str(uuid.uuid4())
    row = conn.execute(text("""
        INSERT INTO fabric_runs (id,source_id,is_demo,kind,state,idempotency_key,request_payload,scope_description)
        VALUES (:id,:source,:demo,:kind,'queued',:key,CAST(:body AS jsonb),:scope)
        ON CONFLICT (idempotency_key) DO NOTHING RETURNING *"""),
        {"id": str(uuid.uuid4()), "source": source_id, "demo": is_demo, "kind": kind, "key": key,
         "body": canonical(body), "scope": scope}).mappings().first()
    if row is not None:
        return row, True
    row = conn.execute(text("SELECT * FROM fabric_runs WHERE idempotency_key=:key"), {"key": key}).mappings().one()
    if (row["source_id"], row["kind"]) != (source_id, kind):
        raise FabricError("idempotency_conflict", "这个幂等键已用于别的来源或别的任务", 409)
    return row, False


LEGACY_RETIRED = ("legacy_retired", "旧文档冻结桥 legacy_documents 已退役：不再写入，旧版本按旧编号仍可读")


def import_archive(request: ArchiveImport, key: str | None = None):
    """导入一包原件（场景回放、本地文件），和抓取一样存成版本。proof.available_at 给了的，这批新版本在
    public_history_reconstruction 模式下从那个时间起可见。图包来源没有投影函数，不能导入（unsupported_source）。"""
    if request.source_id == "legacy_documents":
        raise FabricError(*LEGACY_RETIRED, 410)
    prepared = [(item, project_record(request.source_id, item)) for item in request.records]
    body = request.model_dump(mode="json")
    body["records"] = [{"source_record_id": r.source_record_id, "record_kind": r.record_kind}
                       for r in request.records]  # 原件已存在版本里，运行只记清单
    with fabric_engine().begin() as conn:
        run, fresh = _new_run(conn, request.source_id, request.is_demo, "archive", body, key,
                              request.scope_description)
        if fresh:
            coverage = {"declared_count": request.declared_count, "complete": request.declared_complete,
                        "stop_reason": "end_of_declared_manifest"}
            _publish(conn, run, prepared, _now(conn), coverage,
                     available_at=request.proof.available_at if request.proof else None)
        return _view(_run(conn, run["id"]))


def create_fetch(request: FetchRequest, key: str | None = None):
    """建一条采集任务（还没读）。返回 (运行, 是否新建)：幂等键用过就是原来那条。"""
    with fabric_engine().begin() as conn:
        row, fresh = _new_run(conn, request.source_id, False, "fetch", request.model_dump(mode="json", exclude_none=True),
                              key, "公开有界检索：" + request.query)
        return _view(row), fresh


def job_input(run_id, attempt) -> FetchRequest:
    """采集作业开始：任务从 queued 改成 running，返回要读的请求。"""
    with fabric_engine().begin() as conn:
        row = _run(conn, run_id, lock=True)
        if row["kind"] != "fetch" or row["state"] != "queued" or row["attempt"] != attempt:
            raise FabricError("stale_attempt", "该任务已经在跑或跑完了", 409)
        _source(conn, row["source_id"])
        conn.execute(text("UPDATE fabric_runs SET state='running' WHERE id=:id"), {"id": run_id})
        return FetchRequest.model_validate(row["request_payload"])


# 读取结果里原样记进运行 coverage 的部分（不是每个读取插件都有）
REPORTED = ("complete", "upstream_pagination_exhausted", "stop_reason", "requests", "bytes", "source_total",
            "next_continuation", "attachment_coverage", "unread_items", "skipped_items", "window_coverage",
            "truncated_intervals", "backfill", "count_drift", "resume_anchor_lost", "bottom_reached", "dup_ids", "pager_overlaps", "group_counts",
            "bottom_reason")
# 回执里的计数：读取结果有就记（0 和 {} 也记，"没读到" 和 "没有这项" 要分得开）。rows_listed：列表上走过的条数；
# http_status：每种状态码各出现几次（连不上、超时记在 "error" 下）；first_page_rows：列表网页站点读第 1 页时，第 1 页列出的行数
RECEIPT_COUNTS = ("rows_listed", "http_status", "list_requests", "dup_rows", "reread_rows", "first_page_rows", "last_page", "fill_known")


def finish_fetch(run_id, attempt, batch):
    """采集作业读完：把读到的原件存成版本，记下这次读取的情况（读到哪、为什么停、哪些没读到）。"""
    with fabric_engine().begin() as conn:
        run = _run(conn, run_id, lock=True)
        if run["attempt"] != attempt or run["state"] != "running":
            raise FabricError("stale_attempt", "旧任务尝试不得存版本", 409)
        prepared = [(item, project_record(run["source_id"], item)) for item in batch["records"]]
        coverage = {key: batch.get(key) for key in REPORTED[:6]}
        coverage.update({key: batch[key] for key in REPORTED[6:] if batch.get(key)})
        coverage.update({key: batch[key] for key in RECEIPT_COUNTS if batch.get(key) is not None})
        for key in ("attachment_coverage", "unread_items", "skipped_items", "dup_ids", "pager_overlaps"):
            if key in coverage:
                coverage[key] = coverage[key][:500]
        _publish(conn, run, prepared, _now(conn), coverage, error=batch.get("error"), entry=batch.get("entry"))
        return _view(_run(conn, run_id))


def fail_job(run_id, attempt, code, message):
    with fabric_engine().begin() as conn:
        conn.execute(text("""
          UPDATE fabric_runs SET state='failed', completed_at=clock_timestamp(), error=CAST(:error AS jsonb)
          WHERE id=:id AND attempt=:attempt AND state IN ('queued','running')"""),
            {"id": run_id, "attempt": attempt, "error": canonical({"code": code, "message": message})})


# ---- 读 -----------------------------------------------------------------------------------------------


def _cutoff(value):
    try:
        return utc(value)
    except (ValueError, AttributeError):
        raise FabricError("invalid_cutoff", "截止时间必须包含时区", 422) from None


def _eligibility(mode):
    """这个模式下，截止时间 :cutoff 时版本可见的条件。"""
    if mode in ("current", "operational_replay"):
        return "first_seen_at <= :cutoff"
    if mode == "public_history_reconstruction":
        return "proof_available_at IS NOT NULL AND proof_available_at <= :cutoff"
    raise FabricError("unsupported_mode", "不支持该历史读取模式")


def _derived_mode(source_id, mode):
    """图谱和旧文档桥没有公开历史可见时间，不能按 public_history_reconstruction 读。"""
    if source_id in {"primekg_graph", "reviewed_graph", "legacy_documents"} and mode == "public_history_reconstruction":
        raise FabricError("graph_history_unsupported", "图谱和旧文档桥没有公开历史可见时间，只能按首次看到的时间读")


def _open_read(conn, source_id, mode, cutoff):
    """每个按模式读的接口开头都一样：来源可读、模式支持、截止时间不晚于现在。返回 UTC 截止时间。"""
    _derived_mode(source_id, mode)
    source = _source(conn, source_id)
    cutoff = _cutoff(cutoff)
    if cutoff > _now(conn):
        raise FabricError("future_cutoff", "证据截止时间不能晚于服务器当前时间")
    return source, cutoff


# 一条记录"在截止时间下可见的版本"：先按模式和截止时间筛，再排第一。排序：来源自己的版本先于 legacy 迁入的；
# 再看最晚的公开可见/首次看到时间，来源自己的更新时间，最后看发布序号。排序键在 fabric_version_rank
# （V021 以前的版本没有那一行，就从载荷里现算，结果一样）。
_SOURCE_UPDATED_FROM_PAYLOAD = """CASE payload->'source_updated_at'->>'precision'
 WHEN 'instant' THEN (payload->'source_updated_at'->>'value')::timestamptz
 WHEN 'day' THEN (((payload->'source_updated_at'->>'value')::date + interval '1 day' - interval '1 microsecond') AT TIME ZONE 'UTC')
 WHEN 'month' THEN ((((payload->'source_updated_at'->>'value') || '-01')::date + interval '1 month' - interval '1 microsecond') AT TIME ZONE 'UTC')
 WHEN 'year' THEN ((((payload->'source_updated_at'->>'value') || '-01-01')::date + interval '1 year' - interval '1 microsecond') AT TIME ZONE 'UTC')
 ELSE NULL END"""
_ROLE_FROM_PAYLOAD = "COALESCE(payload->'facts'->>'publication_role','source_record')"
_VERSIONS = "fabric_versions LEFT JOIN fabric_version_rank USING (version_id)"
_ROLE = "COALESCE(publication_role," + _ROLE_FROM_PAYLOAD + ")"
_SOURCE_UPDATED_ORDER = (
    "(CASE WHEN publication_role IS NULL THEN " + _SOURCE_UPDATED_FROM_PAYLOAD + " ELSE source_updated_rank END)"
)
_LATEST = (
    "(" + _ROLE + "='migrated_record'),"
    "COALESCE(proof_available_at,first_seen_at) DESC," + _SOURCE_UPDATED_ORDER + " DESC NULLS LAST,published_seq DESC"
)
_DERIVE = (
    "INSERT INTO fabric_version_rank(version_id,publication_role,source_updated_rank) SELECT version_id,"
    + _ROLE_FROM_PAYLOAD + "," + _SOURCE_UPDATED_FROM_PAYLOAD
)


def _ranked(where, mode):
    """WITH 子句：符合 where、在截止时间下可见的版本，每条记录按 _LATEST 编号；n=1 就是此刻可见的那个。"""
    return (
        "WITH eligible AS (SELECT * FROM " + _VERSIONS + " WHERE " + where + " AND " + _eligibility(mode)
        + " AND " + _ROLE + "!='context_reference'), ranked AS (SELECT *,row_number() OVER "
        "(PARTITION BY source_record_id ORDER BY " + _LATEST + ") n FROM eligible) "
    )


def backfill_rank(source_id, *, batch=500):
    """给 V021 以前存的版本补排序键，一次最多 batch 个；返回补了几个。"""
    with fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '30000ms'"))
        return conn.execute(text(
            _DERIVE + " FROM fabric_versions WHERE version_id IN (SELECT h.version_id FROM fabric_versions h "
            "LEFT JOIN fabric_version_rank r ON r.version_id=h.version_id "
            "WHERE h.source_id=:source AND r.version_id IS NULL LIMIT :batch)"),
            {"source": source_id, "batch": batch}).rowcount


# 整源字面检索（ILIKE 扫正文）只在不大的来源上做；大来源请用 POST /api/fabric/search（WeKnora 检索）
LITERAL_SEARCH_MAX_VERSIONS = 20000


def _read_filters(conn, source, is_demo, cutoff, max_seq, run_id, ids, terms, kind):
    """list_records 的筛选条件 (where, 参数, 字面检索条件)。run_id：只读这次运行存下（或用到）的那些记录。"""
    if terms and not ids and not run_id and source["published_seq"] > LITERAL_SEARCH_MAX_VERSIONS:
        raise FabricError("query_budget", f"该来源有 {source['published_seq']} 个版本，整源字面检索太慢；"
                           "请用 POST /api/fabric/search，或给出记录编号、运行编号", 422)
    if len(ids) > 5000 or len(terms) > 3 or any(not 2 <= len(term) <= 120 for term in terms):
        raise FabricError("query_budget", "记录编号最多 5000 个，检索词最多 3 个、每个 2–120 字")
    where = ["source_id=:source", "is_demo=:demo", "published_seq<=:max_seq"]
    params = {"source": source["source_id"], "demo": is_demo, "cutoff": cutoff, "max_seq": max_seq}
    if run_id:
        run = _run(conn, run_id)
        if run["source_id"] != source["source_id"] or run["is_demo"] != is_demo:
            raise FabricError("manifest_mismatch", "运行与来源或 demo 类别不匹配")
        if run["state"] not in ("completed", "partial", "failed"):
            raise FabricError("manifest_not_ready", "运行还没结束", 409)
        where.append("source_record_id IN (SELECT source_record_id FROM fabric_versions "
                     "WHERE version_id=ANY(CAST(:run_versions AS text[])))")
        params["run_versions"] = list(run["version_ids"])
    if ids:
        where.append("source_record_id=ANY(CAST(:ids AS text[]))")
        params["ids"] = sorted(set(ids))
    if kind:
        where.append("record_kind=:kind")
        params["kind"] = kind
    term_clauses = []
    for index, term in enumerate(sorted(set(terms))):
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        # 站点页面的正文只在原件 /parsed/markdown 里（投影不再放一份，fetch.site_crawler.project_capture）
        term_clauses.append(f"(payload->>'title' ILIKE :term{index} ESCAPE '\\' "
                            f"OR payload->>'clean_text' ILIKE :term{index} ESCAPE '\\' "
                            f"OR (CASE WHEN payload->>'clean_text'='' AND payload->'facts'->>'role' IN "
                            f"('web_capture','site_record') THEN (payload->>'raw_content')::jsonb "
                            f"#>> '{{parsed,markdown}}' END) ILIKE :term{index} ESCAPE '\\')")
        params[f"term{index}"] = "%" + escaped + "%"
    return " AND ".join(where), params, " AND ".join(term_clauses) or "true"


# GDELT 线索按它自己的观察时间（source_updated_at，meaning gdelt_first_observed）分窗口读；读每个窗口时留下回执
# （fetch/gdelt_news.py 写进运行的 coverage.window_coverage）。按窗口列线索时，把这些回执一并给出。
LEAD_WINDOW_SOURCES = ("gdelt_doc",)
MAX_WINDOW_RUNS = 200


def _lead_window(source_id, window):
    """线索窗口 (起, 止) 的 UTC 时间，不按窗口读时为 None。"""
    if window == (None, None):
        return None
    try:
        bounds = (utc(window[0]), utc(window[1]))
    except (ValueError, AttributeError, TypeError):
        bounds = None
    if source_id not in LEAD_WINDOW_SOURCES or bounds is None or bounds[0] >= bounds[1]:
        raise FabricError("invalid_window", "线索窗口须给出含时区的起止时间（起点早于终点），且只适用于 GDELT", 422)
    return bounds


def _window_receipts(conn, source_id, is_demo, cutoff, window):
    """这个窗口里各次读取留下的回执：截止时间前结束、读取范围碰到这个窗口的运行；同一个检索词同一个区间，
    以最近一次为准（前一次没读到的，后一次读了）。返回 (回执, 可能没读全的区间)。"""
    rows = conn.execute(text(
        "SELECT request_payload->>'query' AS query, coverage FROM fabric_runs "
        "WHERE source_id=:source AND is_demo=:demo AND kind='fetch' AND state IN ('completed','partial','failed') "
        "AND completed_at<=:cutoff AND jsonb_typeof(coverage->'window_coverage')='array' "
        "AND COALESCE((request_payload->>'updated_until')::timestamptz,completed_at)>:start "
        "AND COALESCE((request_payload->>'updated_since')::timestamptz,completed_at-interval '24 hours')<:end "
        "ORDER BY completed_at,id LIMIT :limit"),
        {"source": source_id, "demo": is_demo, "cutoff": cutoff, "start": window[0], "end": window[1],
         "limit": MAX_WINDOW_RUNS + 1}).mappings().all()
    if len(rows) > MAX_WINDOW_RUNS:
        raise FabricError("window_too_wide", f"窗口内的读取超过 {MAX_WINDOW_RUNS} 次，请缩小窗口", 422)
    latest = {}
    for row in rows:
        for receipt in row["coverage"]["window_coverage"]:
            start, end = receipt.get("start"), receipt.get("end")
            if start is None or end is None or (parse_timestamp(start) < window[1] and parse_timestamp(end) > window[0]):
                latest[(row["query"], start, end)] = receipt
    receipts = list(latest.values())
    return receipts, [{"start": r.get("start"), "end": r.get("end")} for r in receipts if r.get("possibly_truncated")]


def _page(rows, limit):
    """一页的版本（不超过响应字节上限）和后面还有没有。"""
    items, size = [], 0
    for row in rows[:limit]:
        record = VersionRecord.model_validate(row["payload"])
        size += len(record.model_dump_json().encode())
        if size > MAX_RESPONSE_BYTES:
            break
        items.append(record)
    if rows[:limit] and not items:
        raise FabricError("response_budget", "单条来源记录超过响应上限", 413)
    return items, len(rows) > len(items)


def list_records(source_id, is_demo, mode, cutoff, *, run_id=None, source_record_ids=(), terms=(), record_kind=None,
                 limit=25, cursor=None, window=(None, None)):
    """GET /api/fabric/records：每条记录在截止时间下可见的版本，按记录号排序分页。cursor 是上一页给的
    "发布序号上界|最后一个记录号"，原样传回即可。"""
    if source_id == "legacy_documents" and not source_record_ids:
        raise FabricError(*LEGACY_RETIRED, 410)  # 按旧编号读不受影响
    if not 1 <= limit <= 100:
        raise FabricError("query_budget", "每页条数须为1至100")
    window = _lead_window(source_id, window)
    with fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        source, cutoff = _open_read(conn, source_id, mode, cutoff)
        max_seq, last = source["published_seq"], ""
        if cursor:
            try:
                max_seq, last = int(cursor.split("|", 1)[0]), cursor.split("|", 1)[1]
            except (ValueError, IndexError):
                raise FabricError("invalid_cursor", "分页游标无效", 422) from None
        where, params, term_filter = _read_filters(conn, source, is_demo, cutoff, max_seq, run_id,
                                                   source_record_ids, terms, record_kind)
        if window:
            where += " AND " + _SOURCE_UPDATED_ORDER + ">=:window_start AND " + _SOURCE_UPDATED_ORDER + "<:window_end"
            params.update(window_start=window[0], window_end=window[1])
        rows = conn.execute(text(
            _ranked(where, mode) + "SELECT payload FROM ranked WHERE n=1 AND source_record_id>:last AND "
            + term_filter + " ORDER BY source_record_id LIMIT :limit"),
            {**params, "last": last, "limit": limit + 1}).mappings().all()
        items, more = _page(rows, limit)
        items = _gated(conn, items)
        coverage = {"max_seq": max_seq, "has_more": more}
        if window:
            coverage["window_coverage"], coverage["truncated_intervals"] = _window_receipts(
                conn, source_id, is_demo, cutoff, window)
        return RecordCollection(items=items, coverage=coverage,
                                next_cursor=f"{max_seq}|{items[-1].source_record_id}" if more else None)


def read_version(version_id, source_id, source_record_id, is_demo, mode, cutoff):
    """GET /api/fabric/versions/{version_id}：这个固定版本，只要它在这个模式和截止时间下可见。"""
    if not re.fullmatch(r"[0-9a-f]{64}", version_id):
        raise FabricError("version_not_found", "版本不存在", 404)
    with fabric_engine().begin() as conn:
        _, cutoff = _open_read(conn, source_id, mode, cutoff)
        row = conn.execute(text(
            "SELECT payload FROM fabric_versions WHERE version_id=:id AND source_id=:source "
            "AND source_record_id=:record AND is_demo=:demo AND " + _eligibility(mode)),
            {"id": version_id, "source": source_id, "record": source_record_id, "demo": is_demo, "cutoff": cutoff},
        ).mappings().first()
        if row is None:
            raise FabricError("version_not_found", "该版本在当前来源、范围或截止时间下不可见", 404)
        record = VersionRecord.model_validate(row["payload"])
        if source_id == "legacy_documents":
            record = _with_legacy_alias(conn, record, mode, cutoff)
        return _gated(conn, [record])[0]


def _gated(conn, items):
    """PDF 解析质量门（clean/parse_gate.py）：一页版本里没过门的 PDF 版本去掉正文字段、标"解析未过门"。
    /records、/versions、/versions/{id}、/versions/{id}/raw、/changes 都经这里；原件文件 /versions/{id}/original 只用 facts 里的路径和摘要。"""
    from clean import parse_gate

    return parse_gate.redact_records(conn, items)


def _with_legacy_alias(conn, record, mode, cutoff):
    """按旧编号读 legacy 版本：版本原样，附上它迁成了哪个真实来源的哪个版本（legacy_aliases，fetch/legacy_migration.py）。"""
    from fetch.legacy_migration import alias

    site = (record.facts or {}).get("source_site")
    if site:
        _source(conn, site)  # 原站不可读，旧版本也不可读
    info = alias(conn, record.version_id, mode, cutoff)
    return record.model_copy(update={"migration": info}) if info else record


def visible_versions(source_id, is_demo, mode, cutoff, source_record_ids):
    """{记录号: 在这个模式和截止时间下可见的版本号}（store/retrieval.py 核对检索命中用）；不可见的不在结果里。"""
    ids = sorted(set(source_record_ids))
    if not 1 <= len(ids) <= 200:
        raise FabricError("query_budget", "一次最多核对 200 条记录")
    with fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        source, cutoff = _open_read(conn, source_id, mode, cutoff)
        where, params, _ = _read_filters(conn, source, is_demo, cutoff, source["published_seq"], None, ids, (), None)
        rows = conn.execute(text(_ranked(where, mode) + "SELECT source_record_id,version_id FROM ranked WHERE n=1"),
                            params).mappings()
        return {row["source_record_id"]: row["version_id"] for row in rows}


def list_changes(source_id, is_demo, *, after=0, limit=25):
    """GET /api/fabric/changes：发布序号 after 之后新存的版本，按序号。雷达用它跟新增：下次从 next_after 接着读。"""
    if after < 0 or not 1 <= limit <= 100:
        raise FabricError("query_budget", "变更读取参数不合法")
    with fabric_engine().begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        max_seq = _source(conn, source_id)["published_seq"]
        rows = conn.execute(text(
            "SELECT payload FROM fabric_versions WHERE source_id=:source AND is_demo=:demo AND published_seq>:after "
            "AND published_seq<=:max_seq ORDER BY published_seq LIMIT :limit"),
            {"source": source_id, "demo": is_demo, "after": after, "max_seq": max_seq, "limit": limit + 1},
        ).mappings().all()
        items, more = _page(rows, limit)
        items = _gated(conn, items)
        return {"schema_version": "datafabric.history.changes.v1",
                "items": [item.model_dump(mode="json") for item in items], "max_seq": max_seq,
                "next_after": items[-1].published_seq if more else max_seq}


def versions_by_id(version_ids):
    """GET /api/fabric/versions?version_ids=a,b：按版本号批量取版本，条目和 /changes 的一样（带 source_id、source_record_id）。
    不存在的、或来源 read_enabled 关着的，列在 missing 里。按主键查，一次最多 100 个。"""
    if not 1 <= len(version_ids) <= 100 or any(not re.fullmatch(r"[0-9a-f]{64}", v) for v in version_ids):
        raise FabricError("query_budget", "一次最多 100 个合法版本号", 422)
    with fabric_engine().begin() as conn:
        rows = conn.execute(text(
            "SELECT v.payload FROM fabric_versions v JOIN fabric_sources s ON s.source_id=v.source_id "
            "WHERE v.version_id=ANY(:ids) AND s.read_enabled"), {"ids": list(version_ids)}).mappings().all()
        items, more = _page(rows, len(rows))
        items = _gated(conn, items)
    if more:
        raise FabricError("response_budget", "这些版本合起来超过响应上限，分几次取", 413)
    found = {item.version_id for item in items}
    return {"schema_version": "datafabric.fabric.versions.v1", "items": [item.model_dump(mode="json") for item in items],
            "missing": [v for v in dict.fromkeys(version_ids) if v not in found]}


def version_differences(source_id, is_demo, version_ids, mode, cutoff):
    """GET /api/fabric/version-differences：每个版本的上一版。版本只在原件指纹变了时才新存，所以有上一版就是
    原件变了（kind=raw_changed）；没有上一版是这条记录第一次存（first_adoption）；看不到的是 not_visible。"""
    if not 1 <= len(version_ids) <= 100 or any(not re.fullmatch(r"[0-9a-f]{64}", v) for v in version_ids):
        raise FabricError("query_budget", "一次最多 100 个合法版本号", 422)
    with fabric_engine().begin() as conn:
        _, cutoff = _open_read(conn, source_id, mode, cutoff)
        visible = _eligibility(mode).replace("proof_available_at", "v.proof_available_at").replace(
            "first_seen_at", "v.first_seen_at")
        previous = _eligibility(mode).replace("proof_available_at", "p.proof_available_at").replace(
            "first_seen_at", "p.first_seen_at")
        rows = conn.execute(text(
            "SELECT v.version_id, v.source_record_id, p.version_id AS previous FROM fabric_versions v "
            "LEFT JOIN fabric_versions p ON p.replaced_by=v.version_id AND p.source_record_id=v.source_record_id AND "
            + previous + " "
            "WHERE v.version_id=ANY(:ids) AND v.source_id=:source AND v.is_demo=:demo AND " + visible),
            {"ids": list(version_ids), "source": source_id, "demo": is_demo, "cutoff": cutoff}).mappings().all()
    found = {row["version_id"]: row for row in rows}

    def answer(version_id):
        row = found.get(version_id)
        if row is None:
            return {"state": "not_visible"}
        if row["previous"] is None:
            return {"state": "first_adoption", "source_record_id": row["source_record_id"]}
        return {"state": "compared", "source_record_id": row["source_record_id"], "from_version_id": row["previous"],
                "kind": "raw_changed"}

    return {"schema_version": "datafabric.history.version_differences.v1", "source_id": source_id, "mode": mode,
            "as_of": cutoff.isoformat(), "versions": {v: answer(v) for v in version_ids}}
