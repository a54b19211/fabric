"""定时刷新：来源目录（fetch/catalog.py · WATCHES）里的每个固定刷新（watch）到点就去抓，一段一段读完一个周期。
环境变量 DATAFABRIC_WATCHES 给了（哪怕是 []）就用它的，测试和不抓的实例用。
没给 DATAFABRIC_WATCHES 时，调度只读环境变量 DATAFABRIC_TIERS（逗号分隔，默认 must）里那些档的计划：档位在 fetch/plates.json
（M35），改开关就是改这个环境变量（scheduled_watches）。

常驻派活程序 run/scheduler.py 每隔几秒调一次 refresh_once()，每个到点的 watch 走一步（_step）：
  1. 没有进行中的周期：按 fetch/windows.py 的 cycle_request 定这一周期的请求（更新时间窗口，或"遇到已存的就停"）。
  2. 没有进行中的任务：建一条采集任务（store.records.create_fetch），放进队列（fetch.fetch_job.enqueue_fetch），
     由采集工人去读。任务还没读完：下一轮再看。
  3. 任务读完了（_segment_done）：有续读位置就下一轮读下一段；读到底、读到已存的、或读够 SEGMENTS_PER_CYCLE 段就收工，
     记下窗口检查点，cadence_seconds 秒后开始下一周期。
  出错（_failed）：cadence_seconds 秒后换一个新任务重读这一段；连续 GIVE_UP_AFTER 次就放弃这一周期。
每个 watch 的状态是资料库 fabric_source_watches 里 watch_key 为 _key(watch) 的那一行的 state（一个 JSON）。
几个派活程序同时跑时，一步在锁住这一行的事务里走（SELECT ... FOR UPDATE SKIP LOCKED），别人锁着就跳过，不会重复派活。
磁盘余量不够（store/records.py · disk_status）时不建新的采集任务。抓只用资料库和采集队列（Redis），不用图谱的库。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, time, timedelta, timezone

from pydantic import Field, model_validator
from sqlalchemy import text

from fetch import fetch_job, plates, rate, reconcile, transport
from fetch.catalog import WATCHABLE, WATCHES, spec
from fetch.windows import SEGMENTS_PER_CYCLE, cycle_request, first_unread
from store import records
from store.record_models import FabricError, FetchRequest, Model, canonical, sha256
from store.timestamps import parse_timestamp

GIVE_UP_AFTER = 3  # 同一周期连续失败这么多次，放弃这一周期
SITE_REFUSED = "source_site_refused"  # M44：站点明确拒绝（403、412、验证页）：入口停住（blocked），不自己隔天重试，等人处理
REFUSED_CODES = ("403", "412")
REFUSED_TEXT = re.compile(r"HTTP\s*(?:403|412)\b|验证页|site_refused")


def site_refused(run) -> bool:
    """这一段失败的运行是不是被站点明确拒绝：回执里 http_status 出现过 403 或 412，或错误码是 site_refused，或错误原话里有
    HTTP 403、HTTP 412、验证页。只对已经失败的一段用（M44）；超时、429、5xx 不算，照旧换新任务重读。"""
    counts = (run.coverage or {}).get("http_status") or {}
    if any(str(code) in REFUSED_CODES and counts[code] for code in counts):
        return True
    error = run.error or {}
    return bool(REFUSED_TEXT.search(f"{error.get('code') or ''} {error.get('message') or ''}"))


class SourceWatch(Model):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,60}$")
    request: FetchRequest
    cadence_seconds: int = Field(default=3600, gt=0, le=604800)
    lookback_days: int = Field(default=30, ge=1, le=3650)  # 还没有窗口检查点时回看几天

    @model_validator(mode="after")
    def fits_the_source(self):
        source, request = self.request.source_id, self.request
        if source not in WATCHABLE:
            raise ValueError("只有来源目录里已接通、有增量读法的来源能定时刷新")
        if self.cadence_seconds < spec(source).incremental.min_cadence_seconds:
            raise ValueError("刷新间隔短于该来源目录声明的下限")
        if request.continuation or request.updated_since or request.updated_until or request.known_stop:
            raise ValueError("续读位置、更新窗口和 known_stop 由每个周期自己填，配置里不写")
        if source in ("europe_pmc", "clinicaltrials") and len(request.query) > 400:
            raise ValueError("论文/临床的检索词要给更新日期条件留出长度")
        ids = request.source_record_ids
        if source == "sec_companyfacts" and (request.query != "*" or not ids
                                             or len(ids) > min(request.max_pages, request.max_records)):
            raise ValueError("SEC 要给明确的概念清单，页数和条数预算要够读完清单")
        return self


def _validated(config):
    try:
        values = [SourceWatch.model_validate(value) for value in config]
    except (ValueError, TypeError):
        raise FabricError("source_watch_configuration", "固定刷新配置无效") from None
    if len({value.id for value in values}) != len(values):
        raise FabricError("source_watch_configuration", "固定刷新的 id 重复")
    return values


def watches():
    """固定刷新的计划（配置的全部，不分档）。配置不对报错，一个也不刷新。"""
    try:
        given = os.environ.get("DATAFABRIC_WATCHES")  # 没给：用来源目录里的计划（fetch/catalog.py · WATCHES）
        config = json.loads(given) if given is not None else WATCHES
    except ValueError:
        raise FabricError("source_watch_configuration", "固定刷新配置无效") from None
    return _validated(config)


def catalog_watches():
    """来源目录里的全部计划（WATCHES），不看环境变量：对账（fetch/coverage.py）按它一个计划一行。"""
    return _validated(WATCHES)


def scheduled_watches():
    """调度这一轮要走的计划。DATAFABRIC_WATCHES 给了就全用它的（ops/recollect.py、测试）；没给就是来源目录里的计划，
    只留 DATAFABRIC_TIERS（逗号分隔，默认 must）里那些档的，加上清单里单独写了 \"open\": true 的入口；off 档任何时候都不读（档位见 fetch/plates.json，清单里没有的计划不调度）。"""
    configured = watches()
    if os.environ.get("DATAFABRIC_WATCHES") is not None:
        return configured
    try:
        tiers, listed = plates.enabled_tiers(), plates.by_watch()
    except ValueError:
        raise FabricError("source_watch_configuration", "DATAFABRIC_TIERS 配置无效") from None
    return [watch for watch in configured if watch.id in listed and plates.is_scheduled(listed[watch.id], tiers)]


def _key(watch):
    """状态行的键：配置（补齐默认值）的 sha256；改了配置就是新 watch。和以前存在 publication_outbox 时的 event_key 同一算法
    （所以不算后来才有的 known_stop、cycle_started_at），旧状态要搬过来时按键对得上。"""
    data = watch.model_dump(mode="json")
    data["request"].pop("known_stop")
    data["request"].pop("cycle_started_at")  # M39-R7 加的请求字段：不进键，不然每个计划都成了新 watch、旧状态丢了
    data["request"].pop("page_size")  # M39-R12 补漏的请求字段：同上
    data["request"].pop("fill")
    return "source-watch:" + sha256(canonical(data))


def refresh_once():
    """每个到点的 watch 走一步，返回这一轮走了的 [{"watch_id", "state"}]；来源的开关关着的记 "disabled"，不抓。
    没有配置时什么都不做。"""
    configured = scheduled_watches()
    if not configured:
        return []
    engine = records.fabric_engine()
    with engine.begin() as conn:  # 两个开关（V047）都开着的来源才定时抓；管理员经 /api/fabric/admin/sources 改
        enabled = set(conn.execute(text(
            "SELECT source_id FROM fabric_sources WHERE read_enabled AND fetch_enabled")).scalars())
    results = []
    for watch in configured:
        if watch.request.source_id not in enabled:
            results.append({"watch_id": watch.id, "state": "disabled"})
            continue
        key = _key(watch)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO fabric_source_watches (watch_key, watch_id) VALUES (:key, :id) "
                              "ON CONFLICT (watch_key) DO NOTHING"), {"key": key, "id": watch.id})
        with engine.begin() as conn:
            row = conn.execute(text("SELECT state, clock_timestamp() AS now FROM fabric_source_watches "
                                    "WHERE watch_key = :key FOR UPDATE SKIP LOCKED"), {"key": key}).first()
            if row is None:  # 另一个派活程序正在走这一步
                continue
            state, now = dict(row.state), row.now
            if state.get("site_refused"):  # M44：被站点拒绝停住的入口，调度不再碰；人手动 recollect 才放开（ops/recollect.py make_due）
                results.append({"watch_id": watch.id, "state": "blocked"})
                continue
            waiting = state.get("state") in ("idle", "failed", "blocked") and state.get("next_check_at")
            if waiting and parse_timestamp(state["next_check_at"]) > now:
                continue
            _step(watch, state, now)
            conn.execute(text("UPDATE fabric_source_watches SET state = CAST(:state AS jsonb), "
                              "updated_at = clock_timestamp() WHERE watch_key = :key"),
                         {"key": key, "state": canonical(state)})
        results.append({"watch_id": watch.id, "state": state["state"]})
    return results


def _cycle_request(watch, state, now):
    """这一周期的请求。回填周期（state["backfill"]，M41-R1）：用计划自己的查询式，不带更新日期窗口，不在已存的上停，一段接一段读到底；
    其余的照 fetch/windows.py。"""
    if state.get("backfill"):
        return watch.request.model_dump(mode="json"), None, None
    return cycle_request(watch, state, now)


def begin_backfill(watch) -> bool:
    """ops/recollect.py --backfill 开头调（M41-R1）：在计划状态里记 backfill 和开始时间，下一个新周期（_step）就按回填读。
    状态行不存在就建（和 refresh_once 一样）。已经在回填（上次中断）：不动，接着读，返回 True；有普通的窗口周期在进行中：
    拒绝（FabricError backfill_cycle_in_progress），不混着读；其余返回 False。"""
    key = _key(watch)
    with records.fabric_engine().begin() as conn:
        conn.execute(text("INSERT INTO fabric_source_watches (watch_key, watch_id) VALUES (:key, :id) "
                          "ON CONFLICT (watch_key) DO NOTHING"), {"key": key, "id": watch.id})
        row = conn.execute(text("SELECT state, clock_timestamp() AS now FROM fabric_source_watches "
                                "WHERE watch_key = :key FOR UPDATE"), {"key": key}).one()
        state = dict(row.state)
        if state.get("backfill"):
            return True
        if "request" in state:
            raise FabricError("backfill_cycle_in_progress", "这个计划有普通周期正在读，先让它读完", 409)
        state.update(backfill=True, backfill_started_at=row.now.isoformat())
        conn.execute(text("UPDATE fabric_source_watches SET state = CAST(:state AS jsonb), updated_at = clock_timestamp() "
                          "WHERE watch_key = :key"), {"key": key, "state": canonical(state)})
    return False


def backfill_checkpoint(started_at: str) -> str:
    """回填读完后的窗口检查点（M41-R3）：回填开始那天（UTC）的零点再减 2 天，回填期间更新的不漏。"""
    day = parse_timestamp(started_at).astimezone(timezone.utc).date()
    return (datetime.combine(day, time.min, tzinfo=timezone.utc) - timedelta(days=2)).isoformat()


def _step(watch, state, now):
    """这个 watch 的一步：定周期、建任务或看任务、处理读完的一段。出错记进 state（_failed）。"""
    detail = None  # 底层那次运行的错误码和原话（这一段读取失败时才有）
    try:
        if "request" not in state:  # 新的一个周期
            request, start, end = _cycle_request(watch, state, now)
            state.update(watch_id=watch.id, request=request, segments=0, read_all=False,
                         cycle_started_at=now.isoformat(), window_started_at=start.isoformat() if start else None,
                         window_ended_at=end.isoformat() if end else None)
        if state.get("active_run_id"):
            run = records.read_run(state["active_run_id"])
        else:
            if records.disk_status()["low"]:
                raise FabricError("source_watch_disk_low", "磁盘低水位，暂停新的采集", 503)
            request = {**state["request"], "known_stop": 0} if state.get("retry") else state["request"]
            request = {**request, "cycle_started_at": state.get("cycle_started_at")}  # 读取层认周期里的重复行要用（M39-R7）
            run, _ = records.create_fetch(FetchRequest.model_validate(request))
            state["active_run_id"] = run.id
        if run.state in ("queued", "running"):
            if (now - run.created_at).total_seconds() > 3 * fetch_job.JOB_TIMEOUT:  # 采集工人中途死了，任务停在那里
                records.fail_job(run.id, run.attempt, "run_stalled", "采集任务长时间没有结束")
                raise FabricError("source_watch_failed", "采集任务长时间没有结束", 503)
            if run.state == "queued":
                fetch_job.enqueue_fetch(run)  # 已经在队列里的不会再放一次
            state["state"] = "running"
            return
        # items_unread：读到底了，只是有几条读不到（下一周期整份读，见 _segment_done），不算这一段失败
        unread_only = run.coverage.get("stop_reason") == "items_unread"
        if run.state not in ("completed", "partial") or (run.error and not unread_only):
            detail = _run_detail(run)
            if site_refused(run):
                raise FabricError(SITE_REFUSED, "站点拒绝（403、412 或验证页），这个入口停住，等人处理", 403)
            raise FabricError("source_watch_failed", "这一段读取失败", 503)
        state.pop("active_run_id")
        _segment_done(watch, state, run.coverage, now)
    except FabricError as exc:
        _failed(watch, state, exc, now, detail)


def _run_detail(run) -> str:
    """这一段运行失败的原因：运行记录里的错误码和原话（fabric_runs.error 的 code、message），如 "source_read_failed：公开来源读取
    或格式校验失败（HTTP 500）…"。运行没有记错误（没跑完就是失败状态）就写它的状态。"""
    error = run.error or {}
    if error.get("code") or error.get("message"):
        return f"{error.get('code') or ''}：{error.get('message') or ''}"[:500]
    return f"运行状态 {run.state}，没有记错误"


def _bottom(coverage) -> bool:
    """这一段把列表读到底了：来源读到底（upstream_pagination_exhausted），或列表翻到了底、只是有条目读不到（bottom_reached，M37-R6）。"""
    return bool(coverage.get("upstream_pagination_exhausted") or coverage.get("bottom_reached"))


def _quota_wait(state, request, after, coverage, now):
    """openFDA 今天的请求数用完了（stop_reason daily_quota，M37-R3）：这一段读到哪算哪，不算失败，也不算这一周期收工；
    下一段等到明天（下一个 UTC 零点）再从同一个位置接着读。"""
    if after:
        request["continuation"] = after
    state.update(state="idle", error=None, fail_streak=0, retry=False, next_check_at=rate.next_day_start().isoformat(),
                 unclean=state.get("unclean", False) or bool(coverage.get("unread_items")))


def _segment_done(watch, state, coverage, now):
    """读完的一段：还有下一段就接着读，否则这一周期收工。"""
    request, after = state["request"], coverage.get("next_continuation")
    stop = coverage.get("stop_reason")
    if stop == transport.DAILY_QUOTA:
        return _quota_wait(state, request, after, coverage, now)
    had_bottom = bool(state.get("bottom_reached_at"))
    ended = coverage.get("upstream_pagination_exhausted") or stop in (transport.KNOWN, "items_unread")
    if after and after["cursor"] == (request.get("continuation") or {}).get("cursor"):
        raise FabricError("source_watch_no_progress", "续读位置没有前进", 503)
    if not (after or ended or "window_coverage" in coverage):
        raise FabricError("source_watch_no_cursor", "来源提前停下，又没给续读位置", 503)
    state.update(segments=state.get("segments", 0) + 1, fail_streak=0, retry=False, error=None,
                 unclean=state.get("unclean", False) or bool(coverage.get("unread_items")))
    _note_bottom(state, coverage, now)
    enough = _enough(watch, state)
    if after and not enough:
        request["continuation"] = after
        state["state"] = "running"
        return
    _cycle_done(watch, state, coverage, now, had_bottom, gap_free=bool(after or ended))


def _cycle_done(watch, state, coverage, now, had_bottom, gap_free):
    """这一周期收工：记窗口检查点和成功时间，定下一周期要不要整份读，回到 idle。gap_free：这一段不是在窗口中途停下的。"""
    request = state["request"]
    gap = None if gap_free else first_unread(coverage)  # GDELT 读到一半停下：从第一个没读到的窗口接着读
    if state.pop("backfill", None):  # 回填读到底了（M41-R3）：接上日更，检查点是回填开始那天减 2 天；读到底的时间 _note_bottom 已记
        state["window_checkpoint"] = backfill_checkpoint(state["backfill_started_at"])
    elif gap or state.get("window_ended_at"):
        state["window_checkpoint"] = gap or state["window_ended_at"]
    if gap is None:
        state["last_success_at"] = now.isoformat()
    # 这一周期"遇到已存的就停"了，又有条目读不到：它们可能排在已存的后面，下一周期整份读一次。第一次读到底的这一周期（有条目读不到
    # 也记读到底，M37-R6）也一样：从下一周期起才"遇到已存的就停"，这一周期没读到的条目不能被它跳过
    first_bottom = not had_bottom and bool(state.get("bottom_reached_at"))
    state["read_all"] = state.pop("unclean") and (bool(request.get("known_stop")) or first_bottom)
    state.update(state="idle", next_check_at=(now + timedelta(seconds=watch.cadence_seconds)).isoformat())
    del state["request"]
    if _bottom(coverage):  # 这一周期读到底了（有条目读不到也算）：页面不报总数的入口在这里对一次账
        _reconcile(watch, state, now)


def _reconcile(watch, state, now):
    """清单（fetch/plates.json）里 total_from 是 pages 的入口，页面不报总数，只在读到底的那个周期结束时对一次账：这个周期各段
    rows_listed 之和、当时库里这个入口的条数、skipped、unread（和 dup_rows）记进 state["reconciled"]，对账表（fetch/coverage.py）
    取它。只在读到底时写，日常增量的周期不改，直到下一次读到底。"""
    if (plates.by_watch().get(watch.id) or {}).get("total_from") != "pages":
        return
    source, entry = watch.request.source_id, watch.request.query
    with records.fabric_engine().begin() as conn:
        tally = reconcile.cycle_tally(conn, source, entry, now) or {}
        stored = reconcile.stored_counts(conn, [(watch.id, source, entry)])[watch.id]
    state["reconciled"] = {"at": now.isoformat(), "rows_listed": tally.get("rows_listed"), "stored": stored,
                           "skipped": tally.get("skipped", 0), "unread": tally.get("unread", 0),
                           "dup_rows": tally.get("dup_rows", 0), "reread_rows": tally.get("reread_rows", 0),
                           "attachment_timeouts": tally.get("attachment_timeouts", 0), "pager_overlaps": tally.get("pager_overlaps", 0)}


def _enough(watch, state):
    """这一周期读够了吗：从新到旧的列表每周期最多读 SEGMENTS_PER_CYCLE 段，但只对读到过底的入口；没读到过底的
    一段一段续读到底（续读位置每段存在 state 里，进程死了接着读）。"""
    if watch.request.fill:  # 补漏（ops/recollect.py --fill）要把整份列表翻到底：12-02 目录集 1.8 万行每遍只翻了 5 段就收工
        return False
    incremental = spec(watch.request.source_id).incremental
    newest_first = incremental.kind == "stop_at_known" and not incremental.by_group
    return newest_first and state["segments"] >= SEGMENTS_PER_CYCLE and bool(state.get("bottom_reached_at"))


def _note_bottom(state, coverage, now):
    """真读到底（不是读到已存的）：记下读到底的时间，以后才许增量（windows.py）；站上报了总数就记下总数。"""
    if _bottom(coverage):
        state["bottom_reached_at"] = now.isoformat()
    if isinstance(coverage.get("source_total"), int):
        state["source_total"] = coverage["source_total"]


def _failed(watch, state, exc, now, detail=None):
    """出错：cadence_seconds 秒后换一个新任务重读这一段。重读时不在已存的上停（retry）：前面几条可能是失败的这次存下的，
    停在它们上面就跳过了后面没存的。连续 GIVE_UP_AFTER 次放弃这一周期：下一周期从检查点重新规划，"遇到已存的就停"的整份读。"""
    state.pop("active_run_id", None)
    if exc.code == SITE_REFUSED:  # M44：停住，没有下次检查时间，不数放弃；续读位置留着，人手动重采时接着读
        state.update(state="blocked", site_refused=True, refused_at=now.isoformat(), retry=True,
                     error={"code": exc.code, "message": exc.message, "detail": detail}, last_failure_at=now.isoformat())
        state.pop("next_check_at", None)
        return
    later = now + timedelta(seconds=watch.cadence_seconds)
    # error.detail：这一段失败时底层那次运行的错误码和原话（M37-R5）；不是读取失败（磁盘低水位等）没有底层运行，是 None
    state.update(state="blocked" if exc.status == 403 else "failed",
                 error={"code": exc.code, "message": exc.message, "detail": detail},
                 last_failure_at=now.isoformat(), next_check_at=later.isoformat(), retry=True,
                 fail_streak=state.get("fail_streak", 0) + 1)
    if state["fail_streak"] >= GIVE_UP_AFTER and not state.get("backfill"):  # 回填不放弃：放弃就丢了续读位置，要从头读（M41-R1）
        for name in ("request", "segments", "unclean", "retry", "fail_streak"):
            state.pop(name, None)
        state["read_all"] = True


WATCH_FIELDS = ("state", "window_started_at", "window_ended_at", "window_checkpoint", "next_check_at",
                "last_success_at", "last_failure_at", "active_run_id", "error", "bottom_reached_at", "source_total")


def source_health(source_id):
    """GET /api/fabric/source-health：这个来源各固定刷新的状态。雷达读 collection 的 state、last_recorded_success_at、
    last_recorded_failure_at、scope、coverage，和 watches[] 的 watch_id、scope、window_ended_at、state。"""
    configured = {_key(watch): watch for watch in watches() if watch.request.source_id == source_id}
    with records.fabric_engine().begin() as conn:
        records._source(conn, source_id)  # 不可读的来源：403
        found = conn.execute(text("SELECT watch_key, state FROM fabric_source_watches WHERE watch_key = ANY(:keys)"),
                             {"keys": list(configured)})
        saved = dict(found.all())
    rows = []
    for key, watch in configured.items():
        values = {name: saved.get(key, {}).get(name) for name in WATCH_FIELDS}
        rows.append({"watch_id": watch.id, "scope": watch.request.query, **values})

    def latest(name):
        return max((row[name] for row in rows if row[name]), key=parse_timestamp, default=None)

    failing = any(row["state"] in ("failed", "blocked") for row in rows)
    return {
        "source_id": source_id,
        "collection": {  # 这个来源的固定刷新记下的情况，不是整个来源的覆盖
            "state": "failed" if failing else "success" if latest("last_success_at") else "unknown",
            "last_recorded_success_at": latest("last_success_at"),
            "last_recorded_failure_at": latest("last_failure_at"),
            "scope": "recorded_crawl_task_not_whole_source",
            "coverage": "unknown",
        },
        "watches": rows,
    }
