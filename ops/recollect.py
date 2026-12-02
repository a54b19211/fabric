"""按计划重采：把指定的定时计划（fetch/catalog.py · WATCHES）一个接一个驱动到这一周期结束，作业在本进程里内联执行。

干什么：和常驻的 run/scheduler.py 走同一条路（source_refresh.refresh_once 一步一步走），只是不经队列和采集工人，
  由本进程直接跑采集作业，一次一个计划，不并发。只作用于本进程：DATAFABRIC_WATCHES、DATAFABRIC_FETCH_ENABLED 和
  "作业内联执行"的替换都只改本进程，不动任何服务的配置。
怎么跑（仓库根目录，一定经 scripts/fabric.sh，用服务的环境；这个命令会写库，库名要显式给）：
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/recollect.py cde-ftjpz
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/recollect.py nmpa-zhqyi --max-segments 2
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/recollect.py cde-policy --fill      补漏（M39-R12）：读到底后对账不平，换别的每页条数再翻
  FABRIC_DB=fabric_check scripts/fabric.sh run ops/recollect.py ct-drug-trials --backfill [--max-segments N]
      回填（M41-R1）：只给 ClinicalTrials 的计划。不带更新日期窗口，用计划自己的查询式一段（100 条、1 个请求）接一段读到底；
      中断了再跑同一条命令，从记下的续读位置接着读（--max-segments 是这个周期累计的段数，不是这一次跑的）。读到底以后（M41-R3）
      计划状态记下 bottom_reached_at，window_checkpoint 设成回填开始那天（UTC）减 2 天，状态回到 idle；
      读不到的登记（单条超过 1 MiB，M41-R2）逐条写进 /data/tmp/unread-<watch_id>-<YYYYMMDD>.txt（每行 登记号、制表符、原因；没有也写空文件），
      条数超过站上总数的 0.5% 时结果里 unread_over_threshold 是 true（报产品）。读到底的那一行多带 unread、unread_file、window_checkpoint、bottom_reached_at。
先决条件：
  - 环境变量 FABRIC_DB 必须显式给（fabric 或 fabric_check，并且就是 DATAFABRIC_DATABASE_URL 指向的库），否则最后一行
    {"error": "FABRIC_DB_required"}、退出码 2，什么请求都不发（检查在导入业务模块、连库之前）。
  - 门（M39-R4）：FABRIC_DB=fabric（正式库）时，先看 /data/tmp 下最近一份必采档的闸门结果（ops/ready.py --tier must 存的
    ready-<时间>.json）：没有，或者里面 summary.ready 不是 true，最后一行 {"error": "not_ready"}、退出码 3，不连库、不发请求
    （在 FABRIC_DB 检查之后）。不设时限（重采要跑好几天；时限卡在清库那一步，M40）。FABRIC_DB=fabric_check 不受这一条限制。
  - 清单（fetch/plates.json）里档位是 off（不采）的计划拒绝重采：最后一行 {"error": "off_tier_watch", "watch_ids": [...]}、
    退出码 2，不连库、不发请求。指定的计划不受 DATAFABRIC_TIERS 限制（只有常驻调度看它）。
  - 开头先跑 ops/preflight.py 的自检（国内站点必须直连），有不符就退出（退出码 1），不发请求。
每个计划结束打印一行 {"watch_id","state","segments","source_total","stored","http_status","error"}：state 是 idle、failed、blocked，
  或 stopped（--max-segments N：每个计划最多读 N 段就停）；stored 是该来源在库里当前版本（replaced_by is null）的条数；
  http_status 是这次重采各段回执（fabric_runs.coverage.http_status）的状态码次数之和，如 {"200": 61, "error": 2}，
  没有请求（如 disabled）是 {}；要核状态码只认它（G15）。error 带底层那次运行的错误码和原话。最后一行 {"ok", "results": [...]}。完整日志：/data/tmp/recollect-<YYYYMMDD>-<watch_id>.log。
退出码：全部是 idle 或 stopped 为 0，否则 1。
"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ALLOWED_DB = ("fabric", "fabric_check")
TERMINAL = ("idle", "failed", "blocked")
MAX_STEPS = 2000  # 一个计划最多走这么多步（旧脚本 /data/tmp/recollect_1125.py 的上限）
BACKFILL_MAX_STEPS = 20000  # 回填一段要走 2 步（建任务、收结果），约 2,300 段，留够重试的余量
UNREAD_LIMIT = 0.005  # 读不到的超过站上总数的 0.5% 就要报产品（M41-R2）
LOG_DIR = Path("/data/tmp")
READY_DIR = Path("/data/tmp")  # ops/ready.py 存结果的地方（ready-<时间>.json）；门（ready_refusal）从这里找最近一份
NOT_READY_EXIT = 3
QUIET_HOLD = Path("/data/tmp/fabric-quiet-hold")  # 禁读标记文件：在的时候 ops/ready.py 不跑（M42、M43 在采）
SITE_REFUSED_EXIT = 4  # 站点拒绝（403、412、验证页）：停，报项目经理（G11）
LIST_CHANGED_EXIT = 2
# 回填的时段：{来源编号: (开始整点, 结束整点)}，北京时间，跨午夜的开始比结束大。窗口外不读，已读到的位置记在状态里，下次接着读。
# 港交所：授权书的时段条件到手以后在这里登记；巨潮（M50）：22 点到次日 7 点。
WINDOWS: dict[str, tuple[int, int]] = {"cninfo": (22, 7)}
WINDOW_TZ = "Asia/Shanghai"


def say(data) -> None:
    print(json.dumps(data, ensure_ascii=False), flush=True)


def db_refusal(env) -> dict | None:
    """这个进程不许碰库的原因；FABRIC_DB 显式给了、是 fabric 或 fabric_check、并且就是连接串指向的库，才返回 None。"""
    name = env.get("FABRIC_DB")
    if not name:
        return {"error": "FABRIC_DB_required"}
    if name not in ALLOWED_DB:
        return {"error": "FABRIC_DB_invalid"}
    if urlparse(env.get("DATAFABRIC_DATABASE_URL", "")).path != "/" + name:
        return {"error": "FABRIC_DB_mismatch"}  # 没经 scripts/fabric.sh，连接串没有换成 FABRIC_DB
    return None


def ready_refusal(env) -> dict | None:
    """门（M39-R4）：对正式库（FABRIC_DB=fabric）重采之前，最近一份必采档闸门结果（READY_DIR 下 ready-*.json，按文件名里的时间，
    最新的在后）里 summary.ready 得是 true；没有结果、读不了、不是 true 都是 not_ready。别的档位或单个入口（--tier should、--watch）
    的结果不算：它们过了不代表必采档全修好了。隔离库不受这条限制。不设时限。"""
    if env.get("FABRIC_DB") != "fabric":
        return None
    for path in sorted(READY_DIR.glob("ready-*.json"), reverse=True):
        try:
            summary = json.loads(path.read_text(encoding="utf-8")).get("summary") or {}
        except (OSError, ValueError, AttributeError):
            return {"error": "not_ready"}  # 最新的一份读不了：不当它过了
        if summary.get("tier") == "must":
            return None if summary.get("ready") is True else {"error": "not_ready"}
    return {"error": "not_ready"}


def _now():
    from datetime import timezone

    return datetime.now(timezone.utc)


def window_open(source_id: str, moment) -> bool:
    """这个来源现在在不在允许回填的时段里；没登记时段的来源总是在。"""
    from zoneinfo import ZoneInfo

    window = WINDOWS.get(source_id)
    if window is None:
        return True
    hour = moment.astimezone(ZoneInfo(WINDOW_TZ)).hour
    start, end = window
    return (start <= hour < end) if start < end else (hour >= start or hour < end)


def make_due(key: str) -> None:
    """人手动要重采：上一周期留下的"下次检查时间"不再拦这一步（旧状态是 idle/failed 时，refresh_once 会直接跳过）。"""
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        conn.execute(text("UPDATE fabric_source_watches SET state = state - 'next_check_at' - 'site_refused' WHERE watch_key = :k"),
                     {"k": key})


def read_state(key: str) -> dict:
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        return conn.execute(text("SELECT state FROM fabric_source_watches WHERE watch_key = :k"), {"k": key}).scalar() or {}


def stored_count(source_id: str) -> int:
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        return conn.execute(text("SELECT count(*) FROM fabric_versions WHERE source_id = :s AND replaced_by IS NULL"),
                            {"s": source_id}).scalar()


def run_error(source_id: str, since) -> str | None:
    """这次重采里这个来源最近一次出错的运行（fabric_runs.error）的错误码和原话。"""
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        row = conn.execute(text("SELECT error FROM fabric_runs WHERE source_id = :s AND created_at >= :t "
                                "AND error IS NOT NULL ORDER BY created_at DESC LIMIT 1"), {"s": source_id, "t": since}).first()
    return describe(row[0]) if row else None


def http_status_total(source_id: str, since) -> dict:
    """这次重采里这个来源各段运行的回执（coverage.http_status）加起来：每种状态码（连不上、超时是 "error"）一共几次。"""
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        rows = conn.execute(text("SELECT coverage->'http_status' FROM fabric_runs WHERE source_id = :s AND created_at >= :t "
                                 "AND jsonb_typeof(coverage->'http_status') = 'object'"), {"s": source_id, "t": since}).all()
    return add_status([row[0] for row in rows])


def add_status(receipts) -> dict:
    """各段回执里的 http_status 相加。"""
    total: dict = {}
    for receipt in receipts:
        for code, count in receipt.items():
            total[code] = total.get(code, 0) + count
    return dict(sorted(total.items(), key=lambda pair: (pair[0] == "error", pair[0])))


def describe(error) -> str | None:
    if not error:
        return None
    if isinstance(error, dict):
        return f"{error.get('code')}: {error.get('message')}"
    return str(error)


def error_text(ended: str, state: dict, source_id: str, since, max_steps: int = MAX_STEPS) -> str | None:
    """计划结束时的错误：监视这一步的错误，加上底层那次运行的错误码和原话。"""
    if ended == "disabled":
        return "disabled: the source switches (fabric_sources.read_enabled / fetch_enabled) are off in this database"
    if ended == "step_limit":
        return f"step_limit: not finished after {max_steps} steps"
    if ended not in ("failed", "blocked"):
        return None
    parts = [describe(state.get("error")), run_error(source_id, since)]
    return " | ".join(part for part in parts if part) or None


def inline_job(run):
    """作业内联执行（和旧脚本一样，不经队列）。作业失败已经记在运行上（fail_job），这里不让它的异常打断重采。"""
    from fetch.fetch_job import run_fetch_job
    from store import records

    try:
        run_fetch_job(run.id, run.attempt)
    except Exception as exc:  # noqa: BLE001 -- 失败原因在运行记录里，下一步由 source_refresh 读出
        print(f"job raised {type(exc).__name__}", file=sys.stderr, flush=True)
    return records.read_run(run.id)


def drive(watch: dict, max_segments: int, max_steps: int = MAX_STEPS) -> dict:
    """一个计划走到 idle、failed、blocked（或 --max-segments 的 stopped），返回一行结果；逐步日志写 /data/tmp。"""
    from sqlalchemy import text

    from fetch import source_refresh
    from store import records

    os.environ["DATAFABRIC_WATCHES"] = json.dumps([watch])  # 只让这一个计划参与 refresh_once
    plan = source_refresh.watches()[0]
    key, source_id = source_refresh._key(plan), plan.request.source_id
    with records.fabric_engine().begin() as conn:
        since = conn.execute(text("SELECT clock_timestamp()")).scalar()
    make_due(key)
    ended, state, stopped_reason = "step_limit", {}, None
    with open(LOG_DIR / f"recollect-{datetime.now():%Y%m%d}-{plan.id}.log", "a", encoding="utf-8") as log:
        for step in range(max_steps):
            if not window_open(source_id, _now()):  # 时段外：收手，续读位置在状态里，下次接着读
                ended, stopped_reason = "stopped", "outside_window"
                break
            ran = source_refresh.refresh_once()
            state = read_state(key)
            log.write(f"{datetime.now():%H:%M:%S} step={step} state={state.get('state')} segments={state.get('segments')} "
                      f"source_total={state.get('source_total')} error={describe(state.get('error'))}\n")
            log.flush()
            if ran and ran[0]["state"] == "disabled":
                ended = "disabled"
            elif state.get("state") in TERMINAL:
                ended = state["state"]
            elif max_segments and state.get("segments", 0) >= max_segments:
                ended = "stopped"
            else:
                continue
            break
        error = error_text(ended, state, source_id, since, max_steps)
        log.write(f"{datetime.now():%H:%M:%S} end state={ended} error={error}\n")
    return {"watch_id": plan.id, "state": ended, "segments": state.get("segments", 0),
            "source_total": state.get("source_total"), "stored": stored_count(source_id),
            "http_status": http_status_total(source_id, since), "error": error,
            **({"stopped_reason": stopped_reason} if stopped_reason else {})}


def fill_supported(watch: dict) -> bool:
    """补漏只对点击翻页、页面上有"每页条数"控件、配了条目选择器的列表网页入口（cde 的四个入口和 cde_zdyz；M39-R12）。"""
    from fetch.site_profiles import SITE_PROFILES

    profile = SITE_PROFILES.get(watch["request"]["source_id"], {})
    return (profile.get("pagination", {}).get("type") == "js_click" and bool(profile.get("page_sizes"))
            and bool(profile.get("entry_selector")) and profile.get("source_type") != "json_list")


def balanced(row: dict) -> bool:
    """对账平了：站上总数等于存了的加跳过的加读不到的，一条不差（M39-R12 拿它当"读全了"的证明；跨页再出现的行不在里面）。"""
    site = row.get("site_total")
    return site is not None and site == (row.get("stored") or 0) + (row.get("skipped") or 0) + (row.get("unread") or 0)


def fill_sizes(profile: dict) -> list[int]:
    """补漏依次试的每页条数：控件里别的档，从大到小（不含平常读的那一档）。"""
    return [size for size in sorted(profile["page_sizes"], reverse=True) if size != profile.get("page_size")]


def fill_pass(watch: dict, size: int) -> dict:
    """用这个每页条数把列表从头到底翻一遍，算一个新周期：库里已有这个入口现行记录的行不读正文、只记数，没有的照常读、照常存。
    返回 {"page_size", "known", "new", "pager_overlaps"}；这一档触发 pager_capped（翻页器翻不到最后一页）的跳过，记 skipped。"""
    from sqlalchemy import text

    from fetch import source_refresh
    from store import records

    request = {**watch["request"], "page_size": size, "fill": True}
    plan_watch = {**watch, "request": request}
    plan = source_refresh.SourceWatch.model_validate(plan_watch)
    key = source_refresh._key(plan)
    with records.fabric_engine().begin() as conn:  # 整份读：不在已存的上停（known_stop 0）
        reset = "state - 'request' - 'segments' - 'retry' - 'fail_streak' - 'active_run_id' - 'error' || CAST('{\"read_all\": true}' AS jsonb)"
        conn.execute(text("UPDATE fabric_source_watches SET state = " + reset + " WHERE watch_key = :k"), {"k": key})
        since = conn.execute(text("SELECT clock_timestamp()")).scalar()
    before = stored_count(plan.request.source_id)
    result = drive(plan_watch, 0)
    if result["state"] != "idle":
        if "pager_capped" in (result.get("error") or ""):
            return {"page_size": size, "skipped": "pager_capped", "error": result["error"]}
        return {"page_size": size, "skipped": "failed", "error": result["error"]}
    with records.fabric_engine().begin() as conn:
        known, overlaps = conn.execute(text(
            "SELECT coalesce(sum((coverage->>'fill_known')::int), 0), coalesce(sum(jsonb_array_length(coalesce(coverage->'pager_overlaps', '[]'))), 0) "
            "FROM fabric_runs WHERE source_id = :s AND request_payload->>'query' = :q AND created_at >= :t AND state IN ('completed', 'partial')"),
            {"s": plan.request.source_id, "q": plan.request.query, "t": since}).one()
    return {"page_size": size, "known": int(known), "new": stored_count(plan.request.source_id) - before, "pager_overlaps": int(overlaps)}


def clear_fill_request(watch: dict) -> None:
    """补漏收尾：补漏和日常读取共用同一行计划状态（键不含 page_size、fill）。最后一遍要是失败了，状态里留着补漏的请求
    （fill、小的每页条数）和 retry，日常调度到点会拿它重试补漏、越试越失败（12-02 目录集：每页 10 条那一遍失败后，
    日常读取重发的就是它）。这里把补漏留下的请求、错误、重试拿掉，状态回到 idle、下次检查时间清掉，交还日常读取。
    状态里的请求不是补漏的就不动。"""
    from sqlalchemy import text

    from fetch import source_refresh
    from store import records

    key = source_refresh._key(source_refresh.SourceWatch.model_validate(watch))
    clean = ("(state - 'request' - 'retry' - 'active_run_id' - 'error' - 'fail_streak' - 'segments' - 'read_all' - 'next_check_at') "
             "|| CAST('{\"state\": \"idle\"}' AS jsonb)")
    with records.fabric_engine().begin() as conn:
        conn.execute(text("UPDATE fabric_source_watches SET state = " + clean +
                          " WHERE watch_key = :k AND (state->'request'->>'fill') = 'true'"), {"k": key})


def fill(watch: dict) -> tuple[dict, int]:
    """补漏 ops/recollect.py <watch_id> --fill（M39-R12）。返回（最后一行，退出码）。
    不支持的入口、没读到过底的：{"error": "fill_unsupported"}；已经平了：不发请求，fill 是空的；有着落的比站上总数多（站上撤了条目，
    不是漏）：不发请求，balanced 记 false；不平：依次换别的每页条数，各翻一遍，平了就停；试完还不平：balanced false，退出码 1。"""
    from fetch import coverage, source_refresh
    from fetch.site_profiles import SITE_PROFILES

    plan = source_refresh.SourceWatch.model_validate(watch)
    state = read_state(source_refresh._key(plan))
    if not fill_supported(watch) or not state.get("bottom_reached_at"):
        return {"error": "fill_unsupported", "watch_id": watch["id"]}, 2
    row = coverage.row_of(watch["id"])
    if balanced(row):
        return {"watch_id": watch["id"], "fill": [], "balanced": True}, 0
    if (row["stored"] or 0) + (row["skipped"] or 0) + (row["unread"] or 0) > (row["site_total"] or 0):
        return {"watch_id": watch["id"], "fill": [], "balanced": False, "note": "有着落的比站上总数多（站上撤了条目），补漏不管"}, 1
    tried = []
    try:
        for size in fill_sizes(SITE_PROFILES[watch["request"]["source_id"]]):
            tried.append(fill_pass(watch, size))
            if balanced(coverage.row_of(watch["id"])):
                return {"watch_id": watch["id"], "fill": tried, "balanced": True}, 0
        return {"watch_id": watch["id"], "fill": tried, "balanced": False}, 1
    finally:
        clear_fill_request(watch)


def cycle_unread(source_id: str, query: str, since) -> list[tuple[str, str]]:
    """这个周期（since 是计划状态里的 cycle_started_at）里各段回执的 unread_items：[(登记号, 原因)]，同一个登记号只留第一次出现的。
    只看成功的段（失败的一段重读时换了新任务，不算）。"""
    from sqlalchemy import text

    from store import records

    with records.fabric_engine().begin() as conn:
        found = conn.execute(text(
            "SELECT e->>'url', e->>'reason' FROM fabric_runs r CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN "
            "jsonb_typeof(r.coverage->'unread_items') = 'array' THEN r.coverage->'unread_items' ELSE '[]'::jsonb END) e "
            "WHERE r.source_id = :s AND NOT r.is_demo AND r.request_payload->>'query' = :q AND r.state IN ('completed', 'partial') "
            "AND r.created_at >= CAST(:t AS timestamptz) ORDER BY r.created_at, r.id"), {"s": source_id, "q": query, "t": since}).all()
    return _first_seen(found)


def _first_seen(rows) -> list[tuple[str, str]]:
    """同一个登记号只留第一次出现的那一行，顺序不变。"""
    seen: dict[str, str] = {}
    for ident, reason in rows:
        seen.setdefault(ident, reason)
    return list(seen.items())


def write_unread(watch_id: str, rows: list[tuple[str, str]]) -> Path:
    """读不到的清单 /data/tmp/unread-<watch_id>-<YYYYMMDD>.txt（M41-R2）：每行 登记号、制表符、原因；没有也写一个空文件，
    这样同一天重跑一遍，旧的清单不会留着充数。"""
    path = LOG_DIR / f"unread-{watch_id}-{datetime.now():%Y%m%d}.txt"
    path.write_text("".join(f"{ident}\t{' '.join(str(reason).split())}\n" for ident, reason in rows), encoding="utf-8")
    return path


def backfill_supported(watch: dict) -> bool:
    """回填给两类计划：ClinicalTrials（按更新日期窗口读的来源里，只有它的查询式可以不带窗口读全量），和目录里写了 backfill、
    又是分组读取的来源（港交所两个，M48、M50 起还有 SEC、巨潮；回填周期不带 known_stop，每家读全部）。"""
    from fetch.catalog import spec

    source = watch["request"]["source_id"]
    if source == "clinicaltrials":
        return True
    found = spec(source)
    return bool(found.incremental.by_group and found.backfill)


def is_group_source(watch: dict) -> bool:
    from fetch.catalog import spec

    return bool(spec(watch["request"]["source_id"]).incremental.by_group)


def check_list_version(plan, resumed: bool) -> dict | None:
    """分组来源回填：续读位置是“第几家”，名单中间改了序号就错位。开始时把名单版本记进计划状态，续跑时不一样就拒绝。"""
    from sqlalchemy import text

    from fetch import listed, source_refresh
    from store import records

    key, current = source_refresh._key(plan), listed.version()
    noted = read_state(key).get("backfill_list_version")
    if resumed and noted not in (None, current):
        return {"watch_id": plan.id, "state": "failed", "error": f"list_changed_during_backfill: 名单版本 {noted} → {current}"}
    with records.fabric_engine().begin() as conn:
        conn.execute(text("UPDATE fabric_source_watches SET state = state || jsonb_build_object('backfill_list_version', CAST(:v AS text)) "
                          "WHERE watch_key = :k"), {"v": current, "k": key})
    return None


def finish_backfill(watch: dict) -> dict:
    """回填读到底（计划回到 idle）以后：写读不到的清单，返回要并进结果行的几项（M41-R2、R3）。"""
    from fetch import source_refresh

    plan = source_refresh.SourceWatch.model_validate(watch)
    state = read_state(source_refresh._key(plan))
    rows = cycle_unread(plan.request.source_id, plan.request.query, state["cycle_started_at"])
    path = write_unread(plan.id, rows)
    total = state.get("source_total") or 0
    if is_group_source(watch):  # 分组来源没有一个总数：取各家站上数之和
        from fetch import group_counts

        total = sum(row["site_total"] or 0 for row in group_counts.table(plan.id)[0])
    return {"unread": len(rows), "unread_file": str(path), "unread_over_threshold": len(rows) > total * UNREAD_LIMIT,
            "window_checkpoint": state.get("window_checkpoint"), "bottom_reached_at": state.get("bottom_reached_at")}


def backfill(watch: dict, max_segments: int) -> dict:
    """ops/recollect.py <watch_id> --backfill（M41-R1）：在计划状态里记下回填，再照平常一样一步一步走到这一周期结束。
    返回一行结果（同 drive）；有普通周期在读：{"error": "backfill_cycle_in_progress"}。"""
    from fetch import source_refresh
    from store.record_models import FabricError

    plan = source_refresh.SourceWatch.model_validate(watch)
    try:
        resumed = source_refresh.begin_backfill(plan)
    except FabricError as exc:
        return {"watch_id": plan.id, "state": "failed", "error": exc.code + ": " + exc.message}
    if is_group_source(watch):
        refused = check_list_version(plan, resumed)
        if refused:
            return refused
    result = {**drive(watch, max_segments, BACKFILL_MAX_STEPS), "backfill": "resumed" if resumed else "started"}
    return {**result, **finish_backfill(watch)} if result["state"] == "idle" else result


def plan_refusal(watch_ids, by_id) -> tuple[dict, int] | None:
    from fetch import plates

    unknown = [name for name in watch_ids if name not in by_id]
    if unknown:
        return {"error": "unknown_watch", "watch_ids": unknown}, 2
    off = [name for name in watch_ids if plates.tier_of(name) == "off"]
    return ({"error": "off_tier_watch", "watch_ids": off}, 2) if off else None


def backfill_refusal(args, by_id) -> tuple[dict, int] | None:
    """--backfill 只能一次一个计划、不和 --fill 一起，而且只给 ClinicalTrials 的计划（M41-R1）。"""
    if not args.backfill:
        return None
    if args.fill or len(args.watch_ids) != 1:
        return {"error": "backfill_one_watch_alone"}, 2
    if not backfill_supported(by_id[args.watch_ids[0]]):
        return {"error": "backfill_unsupported", "watch_id": args.watch_ids[0]}, 2
    return None


def exit_code(results: list[dict], ok: bool) -> int:
    """退出码：站点拒绝 4（G11，报项目经理）、回填中途名单变了 2、全好 0、其余 1。"""
    errors = " ".join(str(r.get("error") or "") for r in results)
    if "site_refused" in errors:
        return SITE_REFUSED_EXIT
    if "list_changed_during_backfill" in errors:
        return LIST_CHANGED_EXIT
    return 0 if ok else 1


def finish(data, code: int) -> int:
    say(data)
    return code


def main(argv=None) -> int:
    refusal = db_refusal(os.environ)
    if refusal:  # 还没导入任何业务模块、没连库、没发请求
        return finish(refusal, 2)
    not_ready = ready_refusal(os.environ)
    if not_ready:  # 必采档的闸门没过：不连库、不发请求
        return finish(not_ready, NOT_READY_EXIT)
    parser =argparse.ArgumentParser(description="按计划重采（经 scripts/fabric.sh run，FABRIC_DB 必须显式给）")
    parser.add_argument("watch_ids", nargs="+", help="fetch/catalog.py · WATCHES 里的计划 id")
    parser.add_argument("--max-segments", type=int, default=0, help="每个计划最多读几段就停，状态记 stopped（默认读完）")
    parser.add_argument("--fill", action="store_true", help="补漏（M39-R12）：读到过底的点击翻页入口，对账不平时换别的每页条数再翻，只读库里没有的")
    parser.add_argument("--backfill", action="store_true", help="回填（M41-R1）：ClinicalTrials 的计划，不带更新日期窗口一段接一段读到底，再接上日更")
    args = parser.parse_args(argv)

    from fetch.catalog import WATCHES
    from ops.preflight import check_watches

    by_id = {watch["id"]: watch for watch in WATCHES}
    # 不认识的计划、清单里是 off（不采）的、回填用得不对的：不连库、不发请求
    refused = plan_refusal(args.watch_ids, by_id) or backfill_refusal(args, by_id)
    if refused:
        return finish(*refused)
    bad = [row for row in check_watches() if not row["ok"]]
    if bad:
        for row in bad:
            say(row)
        return finish({"error": "preflight_failed", "bad": len(bad)}, 1)

    os.environ["DATAFABRIC_FETCH_ENABLED"] = "true"  # 只在本进程：服务的环境不动
    from fetch import source_refresh

    source_refresh.fetch_job.enqueue_fetch = inline_job
    if args.fill:  # 补漏：一次一个计划（M39-R12）
        if len(args.watch_ids) != 1:
            return finish({"error": "fill_one_watch_at_a_time"}, 2)
        last, code = fill(by_id[args.watch_ids[0]])
        return finish(last, code)
    results = []
    for watch_id in args.watch_ids:
        try:
            result = (backfill if args.backfill else drive)(by_id[watch_id], args.max_segments)
        except Exception as exc:  # noqa: BLE001 -- 一个计划崩了也要出一行，后面的计划不跑
            result = {"watch_id": watch_id, "state": "failed", "segments": 0, "source_total": None, "stored": None,
                      "http_status": {}, "error": f"{type(exc).__name__}: {exc}"}
        say(result)
        results.append(result)
    ok = len(results) == len(args.watch_ids) and all(r["state"] in ("idle", "stopped") for r in results)
    return finish({"ok": ok, "results": results}, exit_code(results, ok))


if __name__ == "__main__":
    sys.exit(main())
