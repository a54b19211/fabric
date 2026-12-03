"""采集资产总账（12-02，2 号开发线）：每天一份"采集资产 × 六大领域"，替代手工改交接页 01-现状。只读：库只读查询，长任务只读进程表、日志和账本。

五列：
  ① 净主文档：总版本数和净独立原件数分开写（净＝现行、去掉附件、去掉 API 与整包双份）；美国登记库试验历史版本表单列。
  ② 实时运行和长任务：登记平台、注册中心、港交所、世卫分段、巨潮的页码或家数、速率、预计完成；报错和积压亮红灯。
  ③ 清洗和附件解析：正文待洗、附件"核心待解"和"已跳过的程序性公告"分开；药审中心行政杂项打标数。
  ④ 下游消费：对象册的对象数和引用了多少原件、知识库检索收了多少篇、采了没进库的提醒。
  ⑤ 每个来源供给六大领域里哪几个、回答哪类问题、药学七方向哪几个（人写的表 fetch/source_domains.json）。

    scripts/fabric.sh run ops/ledger.py [--out-dir /data/docs/家底] [--json 路径] [--atlas-versions 文件]

写三样：<out-dir>/采集资产总账-最新.md、<out-dir>/采集资产总账-YYYYMMDD.md（北京日）、--json（家底页状态卡片经 GET
/api/fabric/collection/ledger 读它）。每天由用户级定时器 datafabric-ledger.timer 跑（ops/ledger_daily.sh 先用 atlas 的包装命令
导出对象册引用过的版本，再跑这里）。连库出错只打印异常类名。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BEIJING = ZoneInfo("Asia/Shanghai")
DOMAINS_PATH = ROOT / "fetch" / "source_domains.json"
TASKS_PATH = ROOT / "ops" / "ledger_tasks.json"
DEFAULT_OUT = "/data/docs/家底"
DEFAULT_JSON = str(Path.home() / ".local/share/datafabric-ledger/ledger-latest.json")
DEFAULT_ATLAS_VERSIONS = str(Path.home() / ".local/share/datafabric-ledger/atlas-versions.txt")
ATLAS_COUNTS_URL = os.environ.get("DATAFABRIC_LEDGER_ATLAS_URL", "http://127.0.0.1:8100/api/inventory/counts")
TAIL_BYTES = 12 * 1024 * 1024
CURRENT = "NOT is_demo AND replaced_by IS NULL"
NOT_ATTACHMENT = "position('#attachment' in source_record_id) = 0"
KIND_NAMES = {"trial": "试验", "application": "受理号", "drug": "药", "org": "机构", "condition": "疾病", "product": "上市产品"}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fmt(n) -> str:
    return "—" if n is None else f"{int(n):,}"


def wan(n) -> str:
    """大数写成"68.2 万"，小数照写。"""
    if n is None:
        return "—"
    return f"{n / 10000:.1f} 万" if n >= 10000 else f"{int(n):,}"


def beijing(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone(BEIJING).strftime("%m-%d %H:%M") if iso else "还没有"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- ① 净主文档


def originals(conn, mapping: dict) -> dict:
    from sqlalchemy import text

    rows = conn.execute(text(
        "SELECT source_id, count(*) AS total, "
        f"count(*) FILTER (WHERE replaced_by IS NULL AND {NOT_ATTACHMENT}) AS current, "
        f"count(*) FILTER (WHERE NOT ({NOT_ATTACHMENT})) AS attachments, "
        "count(*) FILTER (WHERE replaced_by IS NOT NULL) AS replaced, "
        f"count(*) FILTER (WHERE replaced_by IS NULL AND {NOT_ATTACHMENT} AND first_seen_at > now() - interval '24 hours') AS new_24h "
        "FROM fabric_versions WHERE NOT is_demo GROUP BY 1 ORDER BY 1")).mappings().all()
    by_source = {m["source"]: m for m in mapping["sources"]}
    out, net_total = [], 0
    for r in rows:
        info = by_source.get(r["source_id"], {})
        dup = info.get("duplicate_of")
        net = 0 if dup else int(r["current"])
        net_total += net
        out.append({"source": r["source_id"], "name": info.get("name") or "（映射表里没有）", "total": int(r["total"]),
                    "current": int(r["current"]), "attachments": int(r["attachments"]), "replaced": int(r["replaced"]),
                    "new_24h": int(r["new_24h"]), "net": net, "duplicate_of": dup})
    history = conn.execute(text(
        "SELECT count(*) AS rows, count(DISTINCT nct_id) AS trials, min(archive_month) AS first, max(archive_month) AS last "
        "FROM fabric_registry_history")).mappings().one()
    dup_rows = sum(r["current"] for r in out if r["duplicate_of"])
    return {"sources": out, "total_versions": sum(r["total"] for r in out), "current": sum(r["current"] for r in out),
            "attachments": sum(r["attachments"] for r in out), "replaced": sum(r["replaced"] for r in out),
            "package_duplicates": dup_rows, "net": net_total, "new_24h": sum(r["new_24h"] for r in out),
            "registry_history": {k: (int(v) if isinstance(v, int) else v) for k, v in history.items()}}


def reconciliation(conn) -> dict:
    """家底快照（和家底页同一份数）里各入口的状态，加最近一天对账快照里必采入口对平几个（记分表"采够"一行的口径）。"""
    from sqlalchemy import text

    watches = conn.execute(text("SELECT watch_id, source_id, stored, site_total, gap, verdict, state, tier, last_success_at, snapshot_at "
                                "FROM fabric_inventory_watch ORDER BY watch_id")).mappings().all()
    day = conn.execute(text("SELECT max(day) FROM fabric_coverage_daily")).scalar()
    must = conn.execute(text("SELECT count(*) FILTER (WHERE verdict = 'ok') AS ok, count(*) AS total FROM fabric_coverage_daily "
                             "WHERE day = :d AND tier = 'must'"), {"d": day}).mappings().one() if day else {"ok": None, "total": None}
    snap = max((w["snapshot_at"] for w in watches), default=None)
    return {"snapshot_at": snap.isoformat() if snap else None, "coverage_day": day.isoformat() if day else None,
            "must_ok": must["ok"], "must_total": must["total"],
            "watches": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in w.items()} for w in watches]}


# ---------------------------------------------------------------- ② 长任务


def processes() -> dict[int, str]:
    """本机进程的命令行（只读 /proc），不含自己。"""
    found = {}
    for path in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            pid = int(path.split("/")[2])
            if pid == os.getpid():
                continue
            raw = Path(path).read_bytes()
        except (OSError, ValueError):
            continue
        if raw:
            found[pid] = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return found


def running(cmdlines: dict[int, str], needle) -> bool:
    """有没有进程的命令行里带这段字（给一张单就是任一段）；总账自己、测试和编辑器不算。"""
    needles = [needle] if isinstance(needle, str) else list(needle)
    return any(n in line and "ledger" not in line and "pytest" not in line for line in cmdlines.values() for n in needles)


_STAMP = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")


def read_tail(path: str) -> list[str]:
    with open(path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        fh.seek(max(0, size - TAIL_BYTES))
        data = fh.read()
    lines = data.decode("utf-8", "replace").splitlines()
    return lines[1:] if size > TAIL_BYTES else lines


def stamped(lines: list[str]):
    """(时间, 行)：没有时间戳的行沿用上一行的（日志是服务器时区，按 UTC 读）。"""
    when = None
    for line in lines:
        found = _STAMP.match(line)
        if found:
            try:
                when = datetime.fromisoformat(found.group(1).replace("T", " ")).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        yield when, line


def log_facts(path: str, progress: str | None, error_pattern: str, now: datetime) -> dict:
    """一个日志：最后改动时间、近 24 小时报错几处、进度（最新一处匹配和一小时前的匹配，算速率）。"""
    stat = os.stat(path)
    errors, points = 0, []
    err, prog = re.compile(error_pattern), re.compile(progress) if progress else None
    since = now - timedelta(hours=24)
    for when, line in stamped(read_tail(path)):
        if when is not None and when >= since and err.search(line):
            errors += 1
        if prog:
            found = prog.search(line)
            if found and when is not None:
                points.append((when, found.groupdict()))
    return {"modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc), "errors_24h": errors, "points": points}


def rate_of(points: list, hours: float = 3.0):
    """最近 hours 小时里进度走了多少：(每小时多少, 最新值, 最新时间)。没有两个点是 (None, 最新值, 时间)。"""
    if not points:
        return None, None, None
    last_when, last = points[-1]
    cur = int(last["cur"])
    earlier = [(w, int(p["cur"])) for w, p in points if w <= last_when - timedelta(minutes=30) and w >= last_when - timedelta(hours=hours)]
    if not earlier:
        return None, cur, last_when
    first_when, first = earlier[0]
    span = (last_when - first_when).total_seconds() / 3600
    return ((cur - first) / span if span > 0 else None), cur, last_when


def eta_text(remaining, per_hour, now: datetime) -> str:
    if remaining is None:
        return "总量不知道，估不出"
    if remaining <= 0:
        return "已到头"
    if not per_hour or per_hour <= 0:
        return "这几小时没往前走，估不出"
    hours = remaining / per_hour
    return f"约 {hours:.0f} 小时后（北京 {(now + timedelta(hours=hours)).astimezone(BEIJING):%m-%d %H 点}）" if hours < 72 else \
        f"约 {hours / 24:.1f} 天后（北京 {(now + timedelta(hours=hours)).astimezone(BEIJING):%m-%d}）"


def task_pages(task: dict, cfg: dict, cmdlines: dict, now: datetime, new_24h: dict) -> dict:
    out = {"name": task["name"], "red": []}
    alive = running(cmdlines, task["match"])
    out["alive"] = alive
    try:
        facts = log_facts(task["log"], task.get("progress"), cfg["error_pattern"], now)
        for extra in task.get("extra_logs") or []:
            if os.path.exists(extra):
                facts["errors_24h"] += log_facts(extra, None, cfg["error_pattern"], now)["errors_24h"]
    except OSError:
        out["red"].append("日志读不到")
        out.update(progress="读不到", rate="—", eta="—")
        return out
    per_hour, cur, at = rate_of(facts["points"])
    total = task.get("total") or (int(facts["points"][-1][1]["total"]) if facts["points"] and facts["points"][-1][1].get("total") else None)
    unit = task.get("unit", "")
    out["progress"] = (f"第 {cur:,} {unit}" + (f" / 共 {total:,} {unit}" if total else "") if cur is not None else "日志里还没有进度") + \
        (f"（{task['total_note']}）" if task.get("total_note") and total else "")
    out["rate"] = (f"每小时约 {per_hour:.1f} {unit}" if per_hour is not None else "—") + \
        (f"；库里近 24 小时新增 {new_24h.get(task['source'], 0):,} 条" if task.get("source") else "")
    out["eta"] = eta_text(None if total is None or cur is None else total - cur, per_hour, now) if total else \
        (task.get("total_note", "总量不知道") + "，估不出")
    stale = (now - facts["modified"]).total_seconds() / 60
    if not alive:
        out["red"].append("进程不在了")
    elif stale > cfg["stale_minutes"]:
        out["red"].append(f"日志 {stale:.0f} 分钟没动")
    if facts["errors_24h"]:
        out["red"].append(f"近 24 小时日志里有 {facts['errors_24h']} 处报错")
    out["log_modified"] = facts["modified"].isoformat()
    return out


def pid_alive(pidfile: str) -> bool:
    try:
        return Path(f"/proc/{int(Path(pidfile).read_text().strip())}").exists()
    except (OSError, ValueError):
        return False


def slice_ledger(path: str) -> dict | None:
    """世卫分段账本：各状态几段、导完的段合计几个试验、最近一段、每一步的时刻。读不到是 None。"""
    states, trials, last, points = {}, 0, None, []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        state = item.get("state") or "?"
        states[state] = states.get(state, 0) + 1
        trials += int(item.get("trials") or 0) if state == "complete" else 0
        last = item
        if item.get("at"):
            points.append(datetime.fromisoformat(item["at"].replace("Z", "+00:00")))
    return {"states": states, "trials": trials, "last": last, "points": points}


def minutes_since_modified(path: str, now: datetime) -> float | None:
    try:
        return (now - datetime.fromtimestamp(os.stat(path).st_mtime, timezone.utc)).total_seconds() / 60
    except OSError:
        return None


def task_ictrp(task: dict, cfg: dict, now: datetime) -> dict:
    out = {"name": task["name"], "red": [], "alive": pid_alive(task["pidfile"])}
    book = slice_ledger(task["ledger"]) or {"states": {}, "trials": 0, "last": None, "points": []}
    if not book["points"] and not book["states"]:
        out["red"].append("分段账本读不到或是空的")
    states = book["states"]
    recent = [p for p in book["points"] if p >= now - timedelta(hours=3)]
    out["progress"] = (f"已导完 {states.get('complete', 0):,} 段（{book['trials']:,} 个试验）、空段 {states.get('empty', 0):,}、"
                       f"拆小 {states.get('split', 0):,}" + (f"；最近一段 {book['last'].get('prefix')}" if book["last"] else ""))
    out["rate"] = f"近 3 小时每小时约 {len(recent) / 3:.0f} 步"
    out["eta"] = "号段按需要往下拆，总段数事先不知道，估不出"
    bad = sum(v for k, v in states.items() if k not in ("complete", "empty", "split"))
    if bad:
        out["red"].append(f"有 {bad} 段没导成（等下一轮重试）")
    if not out["alive"]:
        out["red"].append("进程不在了")
    stale = minutes_since_modified(task["log"], now)
    if out["alive"] and stale is not None and stale > cfg["stale_minutes"] * 2:  # 世卫回错误页时会隔 1 小时再试，放宽一倍
        out["red"].append(f"日志 {stale:.0f} 分钟没动")
    return out


def _by_list_summary(log: str) -> dict | None:
    """名单补采日志（ops/cninfo_by_list.py 的输出）的收尾一行 {"companies", "read", "new", "stopped", ...}；没有是 None。"""
    for line in reversed(read_tail(log)[-400:]):
        if line.startswith('{"companies"'):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def task_cninfo(task: dict, cfg: dict, cmdlines: dict, now: datetime, new_24h: dict) -> dict:
    """巨潮按名单补采（12-02 项目经理定：原来的 54 家回填不续跑、不扩名单）：名单目录里还没有名单就是"等名单"，不亮灯；
    有了名单，看今晚（北京 22–07 点）名单补采有没有跑。"""
    out = {"name": task["name"], "red": [], "alive": running(cmdlines, task["match"]),
           "rate": f"库里近 24 小时新增 {new_24h.get('cninfo', 0):,} 条", "eta": "按名单读到底；巨潮不给全站总数"}
    lists = sorted(glob.glob(task["list_glob"]))
    if not lists:
        out["progress"] = f"等名单（主人的重点企业名单放进 {os.path.dirname(task['list_glob'])}/ 以后每晚按名单补采）"
        return out
    start, end = task["window_hours"]
    hour = now.astimezone(BEIJING).hour
    in_window = hour >= start or hour < end
    logs = sorted(glob.glob(task["log_glob"]), key=os.path.getmtime)
    if not logs:
        out["progress"] = f"名单 {len(lists)} 份，还没有补采日志"
        if not out["alive"]:
            out["red"].append("有名单，名单补采还没跑过")
        return out
    log = logs[-1]
    modified = datetime.fromtimestamp(os.path.getmtime(log), timezone.utc)
    last = _by_list_summary(log)
    if last:
        stopped = {"outside_window": "到点停", None: "读完"}.get(last.get("stopped"), last.get("stopped") or last.get("error"))
        out["progress"] = (f"上一轮 {last.get('companies', 0)} 家、读 {last.get('read', 0)} 家、跳过已读完 {last.get('skipped_done', 0)} 家，"
                           f"新增 {last.get('new', 0):,} 个版本（{stopped}）")
    else:
        out["progress"] = "日志里没有收尾那一行"
    out["progress"] += f"；日志最后写于北京 {modified.astimezone(BEIJING):%m-%d %H:%M}"
    errors = log_facts(log, None, cfg["error_pattern"], now)["errors_24h"]
    if errors:
        out["red"].append(f"近 24 小时日志里有 {errors} 处报错")
    if in_window and not out["alive"] and (now - modified) > timedelta(minutes=cfg["stale_minutes"]) and not (last and last.get("read") == 0):
        out["red"].append("现在在读取时段里，名单补采没在跑")
    elif (now - modified) > timedelta(hours=26):
        out["red"].append(f"名单补采上一次跑是 {(now - modified).total_seconds() / 3600:.0f} 小时以前")
    return out


def long_tasks(cfg: dict, now: datetime, new_24h: dict) -> list[dict]:
    cmdlines = processes()
    out = []
    for task in cfg["tasks"]:
        if task["kind"] == "pages":
            out.append(task_pages(task, cfg, cmdlines, now, new_24h))
        elif task["kind"] == "ictrp":
            out.append(task_ictrp(task, cfg, now))
        elif task["kind"] == "cninfo":
            out.append(task_cninfo(task, cfg, cmdlines, now, new_24h))
    return out


# ---------------------------------------------------------------- ③ 清洗和附件


def oversize(conn) -> dict:
    """超过单条原件上限、记为读不到的原件（fetch.site_crawler 写进读取回执 unread_items，原因以 OVERSIZE_REASON 开头）：
    一共遇到过几份、其中现在还没存的（这个记录号在来源里一个版本都没有）是哪些。补读前后都按这个数。"""
    from sqlalchemy import text

    from fetch.site_crawler import OVERSIZE_REASON

    rows = conn.execute(text(
        "SELECT r.source_id, u->>'reason' AS reason FROM fabric_runs r, "
        "jsonb_array_elements(COALESCE(r.coverage->'unread_items', '[]'::jsonb)) u "
        "WHERE u->>'reason' LIKE :p"), {"p": OVERSIZE_REASON + "%"}).mappings().all()
    seen = {}
    for r in rows:
        found = re.search(r"record_id ([0-9a-f-]{36})", r["reason"] or "")
        if found:
            seen[(r["source_id"], found.group(1))] = r["reason"]
    missing = []
    for (source, rid), reason in sorted(seen.items()):
        stored = conn.execute(text("SELECT 1 FROM fabric_versions WHERE source_id = :s AND source_record_id = :r LIMIT 1"),
                              {"s": source, "r": rid}).first()
        if not stored:
            missing.append({"source": source, "record_id": rid, "reason": reason})
    by_source = {}
    for source, _ in seen:
        by_source[source] = by_source.get(source, 0) + 1
    return {"seen": len(seen), "seen_by_source": by_source, "missing": missing}


def cleaning(conn) -> dict:
    from sqlalchemy import text

    from clean import attachment_parse, clean_text, derived_text
    from clean.clean_stage import SKIP_SOURCES, stage_key
    from fetch import admin_notice

    docs = conn.execute(text(
        "SELECT v.source_id, count(*) AS docs, "
        "count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id = v.version_id "
        "AND d.processor_version = :pv AND d.status = 'parsed')) AS unclean, "
        "count(*) FILTER (WHERE EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id = v.version_id "
        "AND d.processor_version = :pv AND d.status = 'failed')) AS failed "
        f"FROM fabric_versions v WHERE {CURRENT} AND {NOT_ATTACHMENT} AND v.record_kind <> 'graph' AND NOT (v.source_id = ANY(:skip)) "
        "GROUP BY 1"), {"pv": clean_text.PROCESSOR_VERSION, "skip": list(SKIP_SOURCES)}).mappings().all()
    waiting = conn.execute(text("SELECT count(*) FROM derived_stage_waiting WHERE stage_key = :k"), {"k": stage_key()}).scalar()
    att = conn.execute(text(
        "WITH a AS (SELECT version_id, source_id FROM fabric_versions WHERE NOT is_demo AND replaced_by IS NULL "
        "AND payload->'facts'->>'role' = 'attachment'), "
        "d AS (SELECT DISTINCT ON (version_id) version_id, status, attempt FROM derived_clean_text WHERE processor_version = :pv "
        "ORDER BY version_id, attempt DESC) "
        "SELECT a.source_id, count(*) AS total, count(*) FILTER (WHERE d.status = 'parsed') AS parsed, "
        "count(*) FILTER (WHERE d.status = 'incomplete') AS incomplete, count(*) FILTER (WHERE d.status = 'unsupported') AS unsupported, "
        "count(*) FILTER (WHERE d.status = 'failed' AND d.attempt >= :max) AS failed_out, "
        "count(*) FILTER (WHERE d.version_id IS NULL OR (d.status = 'failed' AND d.attempt < :max)) AS pending "
        "FROM a LEFT JOIN d USING (version_id) GROUP BY 1 ORDER BY 1"),
        {"pv": attachment_parse.PROCESSOR_VERSION, "max": derived_text.MAX_ATTEMPTS}).mappings().all()
    tiers = "|".join(f"({derived_text.hkex_tier_pattern(i)})" for i in range(len(derived_text.HKEX_TIERS)))
    never = "^(" + "|".join(re.escape(n) for n in derived_text.HKEX_NEVER) + ")"
    hk = conn.execute(text(
        "WITH a AS (SELECT v.version_id FROM fabric_versions v WHERE NOT v.is_demo AND v.replaced_by IS NULL "
        "AND v.source_id = ANY(:hk) AND v.payload->'facts'->>'role' = 'attachment' "
        "AND NOT EXISTS (SELECT 1 FROM derived_clean_text d WHERE d.version_id = v.version_id AND d.processor_version = :pv "
        "AND (d.status <> 'failed' OR d.attempt >= :max))), "
        "c AS (SELECT a.version_id, bool_or(COALESCE(p.payload->'facts'->'structured'->>'summary', '') ~ :tiers "
        "AND COALESCE(p.payload->'facts'->'structured'->>'summary', '') !~ :never) AS core FROM a "
        "LEFT JOIN fabric_attachment_links l ON l.attachment_version_id = a.version_id "
        "LEFT JOIN fabric_versions p ON p.version_id = l.parent_version_id GROUP BY 1) "
        "SELECT count(*) FILTER (WHERE core) AS core, count(*) FILTER (WHERE NOT COALESCE(core, false)) AS skipped FROM c"),
        {"hk": list(derived_text.HKEX_SOURCES), "pv": attachment_parse.PROCESSOR_VERSION, "max": derived_text.MAX_ATTEMPTS,
         "tiers": tiers, "never": never}).mappings().one()
    att_rows = [dict(r) for r in att]
    pending_all = sum(r["pending"] for r in att_rows)
    hk_pending = sum(r["pending"] for r in att_rows if r["source_id"] in derived_text.HKEX_SOURCES)
    admin = {}
    for source in admin_notice.sources():
        row = conn.execute(text(f"SELECT count(*) FILTER (WHERE payload->>'title' ~ :re) AS tagged, count(*) AS total FROM fabric_versions "
                                f"WHERE source_id = :s AND {CURRENT} AND {NOT_ATTACHMENT}"),
                           {"s": source, "re": admin_notice.regex_sql(source)}).mappings().one()
        admin[source] = {"tagged": int(row["tagged"]), "total": int(row["total"])}
    return {"docs": [dict(r) for r in docs], "unclean": sum(r["unclean"] for r in docs), "clean_failed": sum(r["failed"] for r in docs),
            "docs_total": sum(r["docs"] for r in docs), "waiting_for_attachments": int(waiting or 0),
            "attachments": att_rows, "attachments_total": sum(r["total"] for r in att_rows),
            "attachments_parsed": sum(r["parsed"] + r["incomplete"] + r["unsupported"] for r in att_rows),
            "attachments_failed_out": sum(r["failed_out"] for r in att_rows),
            "core_pending": pending_all - hk_pending + int(hk["core"] or 0), "skipped_procedural": int(hk["skipped"] or 0),
            "admin_tagged": admin}


# ---------------------------------------------------------------- ④ 下游消费


def atlas_counts(tries: int = 3, wait: float = 10.0) -> dict | None:
    """对象册接口的计数（只读、不要口令）。它自己每条查询 2 秒封顶，忙的时候会回错：隔一会儿再问，最多 tries 次。不走代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last = None
    for attempt in range(tries):
        try:
            with opener.open(ATLAS_COUNTS_URL, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
            if attempt < tries - 1:
                time.sleep(wait)
    print(f"ledger: atlas counts unreadable: {last}", file=sys.stderr)
    return None


def atlas_by_source(conn, path: str, max_age_hours: float = 30) -> dict:
    """对象册引用过的原件按来源数（一条原件的任何一个版本被引用过就算）。文件是 ops/ledger_daily.sh 先导出的。"""
    from sqlalchemy import text

    try:
        stat = os.stat(path)
    except OSError:
        return {"ok": False, "why": "对象册引用清单还没导出"}
    age = (time.time() - stat.st_mtime) / 3600
    ids = [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    found: dict[str, set] = {}
    for i in range(0, len(ids), 20000):
        for source, record in conn.execute(text("SELECT source_id, source_record_id FROM fabric_versions WHERE version_id = ANY(:ids)"),
                                           {"ids": ids[i:i + 20000]}).all():
            found.setdefault(source, set()).add(record)
    return {"ok": True, "versions": len(ids), "stale": age > max_age_hours, "exported_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "records": {source: len(records) for source, records in found.items()}}


def knowledge_base(conn) -> dict:
    from sqlalchemy import text

    rows = conn.execute(text("SELECT v.source_id, p.state, count(DISTINCT p.source_record_id) AS n FROM index_publications p "
                             "LEFT JOIN fabric_versions v ON v.version_id = p.version_id GROUP BY 1, 2")).mappings().all()
    targets = conn.execute(text("SELECT count(*) FROM index_targets")).scalar()
    done = {}
    for r in rows:
        if r["state"] in ("published", "indexed", "ready", "done", "ok"):
            done[r["source_id"]] = done.get(r["source_id"], 0) + int(r["n"])
    return {"targets": int(targets or 0), "by_state": [dict(r) for r in rows], "indexed": done, "indexed_total": sum(done.values())}


# ---------------------------------------------------------------- 汇总、红灯、卡片、成文


def red_collect(rec: dict) -> list[str]:
    """采集这一侧的红灯：必采入口没对平、库里比站上少、入口卡住（家底快照的状态）。"""
    red = []
    short = [w for w in rec["watches"] if w["verdict"] == "short"]
    stuck = [w for w in rec["watches"] if w["state"] == "stuck"]
    if rec["must_total"] and rec["must_ok"] is not None and rec["must_ok"] < rec["must_total"]:
        red.append(f"必采入口对平 {rec['must_ok']}/{rec['must_total']}，{rec['must_total'] - rec['must_ok']} 个没对平")
    if short:
        red.append(f"{len(short)} 个入口库里比站上少（还在补），合计差 {fmt(sum(w['gap'] or 0 for w in short))} 条")
    if stuck:
        red.append(f"{len(stuck)} 个入口卡住")
    return red


def red_clean(cl: dict) -> list[str]:
    checks = (("clean_failed", "正文清洗失败 {} 份"), ("core_pending", "附件核心待解积压 {} 份"),
              ("attachments_failed_out", "附件解析试满 3 次仍失败 {} 份"), ("waiting_for_attachments", "{} 份原件在等附件转成文字才能整理完"))
    return [words.format(fmt(cl[key])) for key, words in checks if cl[key]]


def red_downstream(counts, by_atlas: dict, kb: dict) -> list[str]:
    red = [] if counts is not None else ["对象册计数读不到"]
    if not by_atlas.get("ok"):
        red.append("对象册引用清单没导出：" + by_atlas.get("why", ""))
    elif by_atlas.get("stale"):
        red.append("对象册引用清单超过 30 小时没更新")
    if kb["indexed_total"] == 0:
        red.append("知识库检索一篇都还没收（清库后还没重新送库，搜索索引服务关着）")
    return red


def build(conn, mapping: dict, cfg: dict, atlas_versions_path: str, now: datetime) -> dict:
    ori = originals(conn, mapping)
    rec = reconciliation(conn)
    new_24h = {r["source"]: r["new_24h"] for r in ori["sources"]}
    tasks = long_tasks(cfg, now, new_24h)
    cl = cleaning(conn)
    counts = atlas_counts()
    by_atlas = atlas_by_source(conn, atlas_versions_path)
    kb = knowledge_base(conn)
    big = oversize(conn)
    net_of = {r["source"]: r["net"] for r in ori["sources"]}
    net_of["fabric_registry_history"] = ori["registry_history"]["trials"]
    red = [f"{t['name']}：{x}" for t in tasks for x in t["red"]] + red_collect(rec) + red_clean(cl) + red_downstream(counts, by_atlas, kb)
    if big["missing"]:
        red.append(f"{len(big['missing'])} 份原件超过单条上限没存（明细见 ① 末尾）")
    consumed = (by_atlas.get("records") or {}) if by_atlas.get("ok") else {}
    not_in_atlas = [r for r in ori["sources"] if r["net"] > 0 and not consumed.get(r["source"])]
    domains = domain_table(mapping, net_of, consumed)
    return {"generated_at": now.isoformat(), "day": now.astimezone(BEIJING).date().isoformat(), "originals": ori, "reconciliation": rec,
            "long_tasks": tasks, "cleaning": cl, "atlas": {"counts": counts, "by_source": by_atlas}, "knowledge_base": kb,
            "not_in_atlas": [{"source": r["source"], "name": r["name"], "net": r["net"]} for r in not_in_atlas],
            "domains": domains, "red": red, "oversize": big}


def domain_table(mapping: dict, net_of: dict, consumed: dict) -> dict:
    """每个来源一行；每个领域：有原件的来源、这个领域自己的问题里哪些有来源（问题编号按设计 00 归领域）、净原件合计（单列的历史版本表不加）。"""
    ranges = mapping["domain_questions"]
    rows, per = [], {d: {"sources": [], "questions": set(), "net": 0} for d in mapping["domains"]}
    pharm = {p: [] for p in mapping["pharmacy"]}
    for m in mapping["sources"]:
        net = net_of.get(m["source"], 0)
        live = net > 0 and not m.get("duplicate_of")
        rows.append({"source": m["source"], "name": m["name"], "net": net, "live": live, "domains": m["domains"],
                     "questions": m["questions"], "pharmacy": m["pharmacy"], "duplicate_of": m.get("duplicate_of"),
                     "separate": bool(m.get("separate")), "in_atlas": consumed.get(m["source"], 0)})
        if not live:
            continue
        for d in m["domains"]:
            low, high = ranges[d]
            per[d]["sources"].append(m["name"])
            per[d]["questions"].update(q for q in m["questions"] if low <= q <= high)
            per[d]["net"] += 0 if m.get("separate") else net
        for p in m["pharmacy"]:
            pharm[p].append(m["name"])
    covered = set().union(*(v["questions"] for v in per.values())) | {int(q) for q in mapping.get("not_by_source", {})}
    missing = [q for q in range(1, 39) if q not in covered]
    return {"rows": rows, "by_domain": {d: {"sources": v["sources"], "questions": sorted(v["questions"]), "net": v["net"],
                                            "own": list(range(ranges[d][0], ranges[d][1] + 1))} for d, v in per.items()},
            "by_pharmacy": pharm, "questions_without_source": missing, "question_names": mapping["questions"],
            "not_by_source": mapping.get("not_by_source", {})}


def short_name(name: str) -> str:
    return name.split("（")[0]


def card_originals(o: dict) -> dict:
    h = o["registry_history"]
    return {"title": "净主文档", "big": wan(o["net"]), "unit": "份",
            "lines": [f"总版本 {fmt(o['total_versions'])}：附件 {fmt(o['attachments'])}、旧版本 {fmt(o['replaced'])}、API 与整包双份 {fmt(o['package_duplicates'])}",
                      f"近 24 小时新增 {fmt(o['new_24h'])} 份",
                      f"美国登记库试验历史版本单列：{fmt(h['rows'])} 行（{fmt(h['trials'])} 个试验，{h['first']} 到 {h['last']}）"]}


def card_tasks(tasks: list[dict]) -> dict:
    return {"title": "运行中的长任务", "big": f"{sum(1 for t in tasks if t.get('alive'))}/{len(tasks)}", "unit": "在跑",
            "lines": [f"{short_name(t['name'])}：{t['progress']}；预计完成：{t['eta']}" for t in tasks],
            "red": [f"{short_name(t['name'])}：{'；'.join(t['red'])}" for t in tasks if t["red"]]}


def card_cleaning(c: dict) -> dict:
    admin = sum(v["tagged"] for v in c["admin_tagged"].values())
    return {"title": "清洗和附件解析", "big": wan(c["core_pending"]), "unit": "份核心待解",
            "lines": [f"附件 {fmt(c['attachments_total'])} 份，已转成文字 {fmt(c['attachments_parsed'])}",
                      f"已跳过的程序性公告 {fmt(c['skipped_procedural'])} 份（港交所翌日披露、月报表、通函等，不领、不占额度）",
                      f"正文还没洗成 {fmt(c['unclean'])} 份；另有 {fmt(c['waiting_for_attachments'])} 份在等附件转成文字才能整理完",
                      f"药审中心行政杂项打标 {fmt(admin)} 篇（招聘、党建、预算等，不进刚刚入库）"]}


def card_downstream(led: dict) -> dict:
    counts = (led["atlas"]["counts"] or {}).get("kinds") or {}
    by_atlas, k = led["atlas"]["by_source"], led["knowledge_base"]
    consumed = sum((by_atlas.get("records") or {}).values()) if by_atlas.get("ok") else None
    kinds = "、".join(f"{KIND_NAMES.get(name, name)} {fmt(v)}" for name, v in counts.items())
    return {"title": "下游消费", "big": wan(sum(counts.values())) if counts else "读不到", "unit": "个对象",
            "lines": [f"对象册：{kinds}" if counts else "对象册计数读不到",
                      f"对象册引用了 {fmt(consumed)} 份原件" if consumed is not None else "对象册引用了几份原件：还没导出",
                      f"知识库检索收了 {fmt(k['indexed_total'])} 篇" + ("（还没做到：清库后还没重新送库）" if not k["indexed_total"] else ""),
                      f"采了没进对象册的来源 {len(led['not_in_atlas'])} 个"]}


def card_domains(d: dict) -> dict:
    no_pharm = "、".join(p for p, s in d["by_pharmacy"].items() if not s) or "没有"
    missing = "、".join(f"{q} {d['question_names'][str(q)]}" for q in d["questions_without_source"]) or "没有"
    return {"title": "供给六大领域", "big": f"{38 - len(d['questions_without_source'])}/38", "unit": "个问题有来源",
            "lines": [f"{name}：{len(v['sources'])} 个来源，本领域 {len(v['own'])} 个问题里 {len(v['questions'])} 个有来源" for name, v in d["by_domain"].items()]
            + [f"药学七方向里还没有来源的：{no_pharm}", f"还没有来源的问题：{missing}"]}


def card(led: dict) -> dict:
    """家底页顶部的状态卡片：五列各一个大数、几行话、红灯。全是中文，不带内部编号。"""
    cols = [card_originals(led["originals"]), card_tasks(led["long_tasks"]), card_cleaning(led["cleaning"]),
            card_downstream(led), card_domains(led["domains"])]
    return {"generated_at": datetime.fromisoformat(led["generated_at"]).astimezone(BEIJING).strftime("%m-%d %H:%M"),
            "columns": cols, "red": led["red"], "doc": "/data/docs/家底/采集资产总账-最新.md"}


def md_originals(o: dict, rec: dict) -> list[str]:
    h = o["registry_history"]
    lines = ["## ① 净主文档", "",
             f"- 总版本数 **{fmt(o['total_versions'])}**：现行主文档 {fmt(o['current'])}、附件 {fmt(o['attachments'])}、被新版本替换的旧版本 {fmt(o['replaced'])}。",
             f"- 净独立原件 **{fmt(o['net'])}** 份＝现行、去掉附件、去掉 API 与整包双份（美国药品批准记录和橙皮书的整包 {fmt(o['package_duplicates'])} 行不重复算；"
             "橙皮书整包比 API 多出的那部分是不是 API 没有的，还没核）。",
             f"- 近 24 小时新增 {fmt(o['new_24h'])} 份。家底快照 {beijing(rec['snapshot_at'])}；必采入口对平 {fmt(rec['must_ok'])}/{fmt(rec['must_total'])}"
             f"（{rec['coverage_day'] or '—'} 的对账快照）。",
             f"- 美国登记库试验历史版本（单列，不算进原件）：{fmt(h['rows'])} 行，{fmt(h['trials'])} 个试验，月度归档 {h['first']} 到 {h['last']}。", "",
             "| 来源 | 总版本 | 现行主文档 | 附件 | 旧版本 | 净独立原件 | 近 24 小时新增 |", "|---|---:|---:|---:|---:|---:|---:|"]
    for r in sorted(o["sources"], key=lambda r: -r["total"]):
        net = "整包双份，不算" if r["duplicate_of"] else fmt(r["net"])
        lines.append(f"| {r['name']} | {fmt(r['total'])} | {fmt(r['current'])} | {fmt(r['attachments'])} | {fmt(r['replaced'])} | {net} | {fmt(r['new_24h'])} |")
    return lines + [""]


def md_oversize(big: dict | None) -> list[str]:
    """超上限没存的原件：遇到过几份、现在还缺几份、缺的是哪些（不悄悄缺着）。"""
    if not big:
        return []
    by = "、".join(f"{s} {n} 份" for s, n in sorted(big["seen_by_source"].items())) or "无"
    lines = [f"- 超过单条原件上限、记为读不到的：一共遇到 {fmt(big['seen'])} 份（{by}），现在还没存 {fmt(len(big['missing']))} 份。"]
    lines += [f"  - {m['source']}：{m['reason']}" for m in big["missing"][:50]]
    return lines + [""]


def md_tasks(tasks: list[dict]) -> list[str]:
    lines = ["## ② 实时运行和长任务", "", "| 任务 | 在跑 | 进度 | 速率 | 预计完成 | 红灯 |", "|---|---|---|---|---|---|"]
    for t in tasks:
        red = "【红灯】" + "；".join(t["red"]) if t["red"] else "—"
        lines.append(f"| {t['name']} | {'在' if t.get('alive') else '不在'} | {t['progress']} | {t['rate']} | {t['eta']} | {red} |")
    return lines + [""]


def md_cleaning(c: dict, name_of: dict) -> list[str]:
    admin = "；".join(f"{v['tagged']:,}/{v['total']:,} 篇（{v['tagged'] / v['total'] * 100:.1f}%）" for v in c["admin_tagged"].values() if v["total"])
    lines = ["## ③ 清洗和附件解析", "",
             f"- 正文：要洗的现行原件 {fmt(c['docs_total'])} 份，还没洗成 {fmt(c['unclean'])}（其中洗失败 {fmt(c['clean_failed'])}），"
             f"另有 {fmt(c['waiting_for_attachments'])} 份正文已洗、在等附件转成文字才能整理完（认编号、画像）。",
             f"- 附件 {fmt(c['attachments_total'])} 份：已转成文字 {fmt(c['attachments_parsed'])}，试满 3 次仍失败 {fmt(c['attachments_failed_out'])}。",
             f"- **核心待解 {fmt(c['core_pending'])} 份**（药审中心等各来源的附件，加港交所三档里的年报、中期报告、内幕消息、业绩、交易等公告）。",
             f"- **已跳过的程序性公告 {fmt(c['skipped_procedural'])} 份**（港交所翌日披露报表、月报表、股份购回、通函和其他不在三档里的，不领、不占云端额度；不是积压）。",
             f"- 药审中心行政杂项打标（招聘、党建、预算决算、采购等；只打标不删，不进家底页“刚刚入库”）：{admin or '还没有'}。", "",
             "| 来源 | 附件 | 已转文字 | 不完整 | 不支持 | 试满仍失败 | 待解（含跳过） |", "|---|---:|---:|---:|---:|---:|---:|"]
    for r in c["attachments"]:
        lines.append(f"| {name_of.get(r['source_id'], r['source_id'])} | {fmt(r['total'])} | {fmt(r['parsed'])} | {fmt(r['incomplete'])} | "
                     f"{fmt(r['unsupported'])} | {fmt(r['failed_out'])} | {fmt(r['pending'])} |")
    return lines + [""]


def md_downstream(led: dict) -> list[str]:
    counts, by_atlas, kb, d = led["atlas"]["counts"] or {}, led["atlas"]["by_source"], led["knowledge_base"], led["domains"]
    kinds = "、".join(f"{KIND_NAMES.get(k, k)} {fmt(v)} 个" for k, v in (counts.get("kinds") or {}).items()) if counts else "计数读不到"
    used = f"{fmt(sum(by_atlas['records'].values()))} 份（引用清单导出于北京 {beijing(by_atlas['exported_at'])}）" if by_atlas.get("ok") else "还没导出"
    missing = "、".join(f"{r['name']}（{fmt(r['net'])} 份）" for r in led["not_in_atlas"]) or "没有"
    lines = ["## ④ 下游消费", "", f"- 对象册：{kinds}。", f"- 对象册的说法引用过的原件：{used}。",
             f"- 知识库检索：收了 {fmt(kb['indexed_total'])} 篇" + ("（还没做到：12-02 清库后没有重新送库，搜索索引服务关着）" if not kb["indexed_total"] else "") + "。",
             f"- 采了没进对象册的来源：{missing}。", "",
             "| 来源 | 净独立原件 | 对象册引用了几份 | 知识库收了几篇 |", "|---|---:|---:|---:|"]
    for r in sorted(d["rows"], key=lambda r: -r["net"]):
        if r["net"] or r["in_atlas"]:
            lines.append(f"| {r['name']} | {fmt(r['net'])} | {fmt(r['in_atlas'])} | {fmt(kb['indexed'].get(r['source'], 0))} |")
    return lines + [""]


def md_domains(d: dict) -> list[str]:
    lines = ["## ⑤ 来源 × 六大领域 × 问题 × 药学七方向", "",
             "映射表是人写的（fabric 仓 fetch/source_domains.json）：只说这个来源的原件里有这类事实、能拿来答，不等于今天已经答得出。", "",
             "| 来源 | 净独立原件 | 六大领域 | 回答的问题 | 药学七方向 |", "|---|---:|---|---|---|"]
    for r in d["rows"]:
        net = "整包双份" if r["duplicate_of"] else fmt(r["net"])
        lines.append(f"| {r['name']} | {net} | {'、'.join(r['domains'])} | {'、'.join(str(q) for q in r['questions'])} | {'、'.join(r['pharmacy']) or '—'} |")
    lines += ["", "| 领域 | 有原件的来源数 | 净独立原件合计 | 本领域的问题 | 其中有来源的 | 还没有来源的 |", "|---|---:|---:|---|---|---|"]
    for name, v in d["by_domain"].items():
        lacking = [q for q in v["own"] if q not in v["questions"]]
        lines.append(f"| {name} | {len(v['sources'])} | {fmt(v['net'])} | {v['own'][0]}–{v['own'][-1]} | {'、'.join(str(q) for q in v['questions'])} | "
                     f"{'、'.join(str(q) for q in lacking) or '—'} |")
    missing = "、".join(f"{q}（{d['question_names'][str(q)]}）" for q in d["questions_without_source"]) or "没有"
    return lines + ["", "药学七方向：" + "；".join(f"{p} {len(s)} 个来源" for p, s in d["by_pharmacy"].items()) + "。", "",
                    f"38 个问题里还没有任何来源的：{missing}。" + "".join(f"第 {q} 个{why}。" for q, why in d["not_by_source"].items()), "",
                    "领域的净原件合计里不加试验历史版本表（单列）；一个来源供给几个领域就在几个领域里各算一次。", ""]


def markdown(led: dict) -> str:
    gen = datetime.fromisoformat(led["generated_at"]).astimezone(BEIJING)
    name_of = {m["source"]: m["name"] for m in led["domains"]["rows"]}
    lines = [f"# 采集资产总账（北京 {gen:%Y-%m-%d %H:%M} 自动生成）", "",
             "每天由定时器自动写，替代手工改交接页 01-现状里的采集部分。只读库、日志和账本，不碰在跑的进程。"
             "数和家底页同一份快照、同一套口径（对账按入口，Europe PMC 按专题剥掉时间窗后各数各的）。零写零，没做到的写“还没做到”。", "",
             "## 红灯", ""] + ([f"- 【红灯】{x}" for x in led["red"]] or ["- 没有"]) + [""]
    lines += md_originals(led["originals"], led["reconciliation"]) + md_oversize(led.get("oversize")) + md_tasks(led["long_tasks"]) + md_cleaning(led["cleaning"], name_of)
    lines += md_downstream(led) + md_domains(led["domains"])
    return "\n".join(lines)


def write(led: dict, out_dir: str, json_path: str) -> list[str]:
    day = led["day"].replace("-", "")
    text = markdown(led)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name in ("采集资产总账-最新.md", f"采集资产总账-{day}.md"):
        tmp = out / (name + ".part")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, out / name)
        written.append(str(out / name))
    jp = Path(json_path)
    jp.parent.mkdir(parents=True, exist_ok=True)
    tmp = jp.with_suffix(".part")
    tmp.write_text(json.dumps({**led, "card": card(led)}, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, jp)
    written.append(str(jp))
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="采集资产总账（只读）")
    ap.add_argument("--out-dir", default=DEFAULT_OUT)
    ap.add_argument("--json", default=DEFAULT_JSON)
    ap.add_argument("--atlas-versions", default=DEFAULT_ATLAS_VERSIONS)
    args = ap.parse_args(argv)
    try:
        from sqlalchemy import text

        from store import records

        now = now_utc()
        with records.fabric_engine().connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL statement_timeout = '600s'"))
            led = build(conn, load_json(DOMAINS_PATH), load_json(TASKS_PATH), args.atlas_versions, now)
    except Exception as exc:  # noqa: BLE001 -- 只报类名，原文可能带连接串
        print(f"ledger: {type(exc).__name__}", file=sys.stderr)
        return 1
    for path in write(led, args.out_dir, args.json):
        print(path)
    print(json.dumps({"net": led["originals"]["net"], "red": len(led["red"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
