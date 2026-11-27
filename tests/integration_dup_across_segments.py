"""M39-R7 真库实测：站上重复的行按整个周期算，跨段的那一条 SQL（fetch.site_crawler._earlier_in_cycle）在隔离库 fabric_check 上跑。

怎么跑（不进平常的整目录单测，文件名不是 test_ 开头；一定经 scripts/fabric.sh，库名显式给）：
  FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest -o addopts= -q -p no:cacheprovider tests/integration_dup_across_segments.py
库名不是 fabric_check（FABRIC_DB 或连接串指向别的库）：每个用例都报错（不是跳过），一行都不写。

真的：隔离库、运行记录和版本的写库路径（records.create_fetch → fetch_job.run_fetch_job → read_public → records.finish_fetch）、
_earlier_in_cycle、计划状态（用例 1 走 recollect.drive → source_refresh.refresh_once，周期起点由计划状态写进读取请求）。
换成替身的只有浏览器（列表数据是造的，不出网：fetch_page、download_pdf 一碰就报错）。
造的数据留在隔离库里不用清：每次运行的受理号带这一次的随机标记（token），所以重跑一遍结果一样（T17），不互相干扰。
"""

import json
import os
import uuid
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from fetch import fetch_job, json_list, site_crawler, source_refresh
from fetch.json_list import JsonListDriver
from ops import recollect
from store import records
from store.record_models import FetchContinuation, FetchRequest

ACCEPT = "https://www.cde.org.cn/main/xxgk/listpage/9f9c74c73e0f8f56a8bfbc646055026d"
ENTRY_2024, ENTRY_2025 = ACCEPT + "#2024", ACCEPT + "#2025"
REAL_EARLIER = site_crawler._earlier_in_cycle  # 导入时的那一个：用例里它必须还是它（不许换替身）


def refusal(env) -> str | None:
    """不是隔离库就给原因：FABRIC_DB 和连接串指向的库名都得是 fabric_check。"""
    try:
        database = make_url(env.get("DATAFABRIC_DATABASE_URL", "")).database
    except Exception:  # noqa: BLE001 -- 没配、格式不对
        database = None
    if env.get("FABRIC_DB") != "fabric_check" or database != "fabric_check":
        return "not_the_check_database"
    return None


@pytest.fixture(autouse=True)
def check_database_only(monkeypatch):
    """库名不是 fabric_check：报错（不是跳过），在碰库之前。"""
    why = refusal(os.environ)
    if why:
        pytest.fail(f"{why}: 这个测试只许连隔离库 fabric_check（FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest ...）", pytrace=False)
    assert site_crawler._earlier_in_cycle is REAL_EARLIER and site_crawler._fabric_reader() is not None  # 真 SQL、真库
    monkeypatch.setenv("DATAFABRIC_FETCH_ENABLED", "true")


def no_network(*args, **kwargs):
    raise AssertionError("不该出网")


def row(token, number):
    return {"companys": "某药业", "createdate": "2026-02-03", "acceptidCODE": f"e{token}{number}", "acceptid": f"CXSS{token}{number}",
            "drgnamecn": "某片", "drugtype": "化药", "applytype": "新药"}


def accept(token, number):
    return f"CXSS{token}{number}"


def pages(token, *numbers):
    """站上的列表：numbers 是各行（数字相同的行各栏完全相同），每页 3 行。"""
    rows = [row(token, n) for n in numbers]
    count = -(-len(rows) // 3)
    return [{"records": rows[i * 3:(i + 1) * 3], "pages": count, "current": i + 1, "total": len(rows)} for i in range(count)]


@pytest.fixture
def site(monkeypatch):
    """浏览器换成替身（和单测一样：从续读位置所在的页起，一页一页交），其余都是真的。返回 box：box["now"] 是站上现在的列表。"""
    box = {"now": []}
    monkeypatch.setattr(json_list, "PAGE_SIZE", "3")
    monkeypatch.setattr(site_crawler, "fetch_page", no_network)
    monkeypatch.setattr(site_crawler, "download_pdf", no_network)

    def make(source, profile, query):
        driver = JsonListDriver(source, profile, query)

        def crawl(emit, resume_at):
            now = box["now"]
            skip = resume_at // 3
            driver._begin(now[skip])
            if skip and not emit([None] * (skip * 3)):
                return
            later = iter(now[skip + 1:])
            driver._read_pages(emit, now[skip], skip + 1, lambda: next(later))

        driver._crawl = crawl
        return driver

    monkeypatch.setattr(site_crawler, "make_driver", make)
    return box


def db_now() -> datetime:
    with records.fabric_engine().begin() as conn:
        return conn.execute(text("SELECT clock_timestamp()")).scalar()


def read_leg(query, since, max_records=100, after=None):
    """读一段：建任务、跑作业（真的写库路径）、回这一段的回执。after 是上一段回执里的续读位置。"""
    request = FetchRequest(source_id="cde_xxgk", query=query, max_records=max_records, deadline_seconds=60,
                           cycle_started_at=since, continuation=FetchContinuation(**after) if after else None)
    run, _ = records.create_fetch(request)
    fetch_job.run_fetch_job(run.id, run.attempt)
    done = records.read_run(run.id)
    assert done.state in ("completed", "partial") and not done.error, (done.state, done.error)
    return done.coverage


def stored(token) -> int:
    with records.fabric_engine().begin() as conn:
        return conn.execute(text(
            "SELECT count(*) FROM fabric_versions WHERE source_id = 'cde_xxgk' AND NOT is_demo AND replaced_by IS NULL "
            "AND payload->'facts'->'structured'->'fields'->>'受理号' LIKE :p"), {"p": f"CXSS{token}%"}).scalar()


def new_token() -> str:
    return uuid.uuid4().hex[:8]


def test_the_guard_refuses_every_database_but_the_check_one():
    good = {"FABRIC_DB": "fabric_check", "DATAFABRIC_DATABASE_URL": "postgresql://u@h:5432/fabric_check"}
    assert refusal(good) is None
    assert refusal({**good, "FABRIC_DB": "fabric"}) == "not_the_check_database"
    assert refusal({**good, "DATAFABRIC_DATABASE_URL": "postgresql://u@h:5432/fabric"}) == "not_the_check_database"
    assert refusal({"FABRIC_DB": "fabric_check"}) == "not_the_check_database" and refusal({}) == "not_the_check_database"


def test_a_twin_cut_into_two_segments_through_the_plan_state_is_one_dup_row_in_the_cycles_receipts(site, monkeypatch):
    """用例 1：一对重复行切在两段里，走完整的读取路径，周期起点走计划状态 → 读取请求 → SQL。站上 [1,2,3,4,2',5]（2' 是 2 的重复），每段 3 条：
    第一段存 1、2、3；第二段存 4、5，2' 在库里查到是这个周期前面那一段读到的：记 1 行重复。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 2, 5)
    watch = {"id": f"synthetic-dup-{token}", "request": {"source_id": "cde_xxgk", "query": ACCEPT, "max_records": 3, "deadline_seconds": 60},
             "cadence_seconds": 3600, "lookback_days": 30}
    monkeypatch.setenv("DATAFABRIC_WATCHES", "[]")  # drive 会改它，用例结束时复原
    monkeypatch.setattr(source_refresh.fetch_job, "enqueue_fetch", recollect.inline_job)  # 作业在本进程里内联执行（和 ops/recollect.py 一样）
    begin = db_now()
    result = recollect.drive(watch, 0)
    assert result["state"] == "idle", result
    plan = source_refresh.SourceWatch.model_validate(watch)
    state = recollect.read_state(source_refresh._key(plan))
    with records.fabric_engine().begin() as conn:
        runs = conn.execute(text(
            "SELECT request_payload->>'cycle_started_at' AS since, coverage FROM fabric_runs WHERE source_id = 'cde_xxgk' AND kind = 'fetch' "
            "AND request_payload->>'query' = :q AND created_at >= :t ORDER BY created_at"), {"q": ACCEPT, "t": begin}).mappings().all()
    assert len(runs) == 2, [r["coverage"].get("stop_reason") for r in runs]
    assert {r["since"] for r in runs} != {None} and len({datetime.fromisoformat(r["since"]) for r in runs}) == 1  # 每一段都带这一周期的起点
    assert datetime.fromisoformat(runs[0]["since"]) == datetime.fromisoformat(state["cycle_started_at"])  # 就是计划状态里的那一个
    receipts = [r["coverage"] for r in runs]
    assert [c.get("dup_rows", 0) for c in receipts] == [0, 1] and [c.get("reread_rows", 0) for c in receipts] == [0, 0]
    assert [i for c in receipts for i in c.get("dup_ids", [])] == [accept(token, 2)]
    assert stored(token) == 5  # 站上 6 行，并掉 1 行重复


def test_a_version_stored_in_the_previous_cycle_is_not_a_dup_in_the_new_one(site):
    """用例 2：那个版本是上一周期存的（那次运行在 cycle_started_at 之前）：不记。上一周期两段读完（第二段的续读位置不是空），
    新周期的周期起点在它们之后，读同一份列表：每一行库里都有，都在上一周期的运行里，但不是这个周期的。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 5, 6)
    first_cycle = db_now()
    one = read_leg(ACCEPT, first_cycle, 3)
    two = read_leg(ACCEPT, first_cycle, 3, one["next_continuation"])
    assert two["upstream_pagination_exhausted"] and stored(token) == 6
    second_cycle = db_now()
    again = read_leg(ACCEPT, second_cycle)
    assert again.get("dup_rows") == 0 and again.get("reread_rows") == 0 and again["upstream_pagination_exhausted"]


def test_a_retry_of_the_same_segment_is_not_a_dup(site):
    """用例 3：同一段失败后重试（续读位置相同）：不记。第二段读过一遍（回执在库里），同样的续读位置再读一遍：读到的行在库里，
    也在前面那次运行的版本里，但那次运行的续读位置和这一次相同，是同一段，不是周期里前面的另一段。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 5, 6)
    cycle = db_now()
    one = read_leg(ACCEPT, cycle, 3)
    tried = read_leg(ACCEPT, cycle, 3, one["next_continuation"])
    retried = read_leg(ACCEPT, cycle, 3, one["next_continuation"])
    assert tried.get("dup_rows") == 0 and retried.get("dup_rows") == 0 and retried.get("reread_rows") == 0
    assert stored(token) == 6


def test_a_segment_of_another_entry_of_the_same_source_is_not_a_dup(site):
    """用例 4：前面那一段是同一来源别的入口的（受理 2024 和 2025 两个入口）：不记。2024 入口读完两段（第二段的续读位置不是空），
    2025 入口读同一批行（受理号相同，身份相同）：库里有、也在这个周期里，但那些运行是别的入口的。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 5, 6)
    cycle = db_now()
    one = read_leg(ENTRY_2024, cycle, 3)
    read_leg(ENTRY_2024, cycle, 3, one["next_continuation"])
    other = read_leg(ENTRY_2025, cycle)
    assert other.get("dup_rows") == 0 and other.get("reread_rows") == 0 and other["upstream_pagination_exhausted"]


def test_list_moved_total_up_by_2_between_two_segments_is_2_reread_rows_and_no_dup(site):
    """用例 5（list_moved 的第 1 种）：两段之间总数多 2，没有真重复：reread_rows 2、dup_rows 0；第一段把站上总数记在续读位置里。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 5, 6)
    cycle = db_now()
    one = read_leg(ACCEPT, cycle, 3)
    assert json.loads(one["next_continuation"]["cursor"])["tot"] == 6
    site["now"] = pages(token, 91, 92, 1, 2, 3, 4, 5, 6)  # 前面多了 2 行，旧的行整体往后挪 2 行
    two = read_leg(ACCEPT, cycle, 100, one["next_continuation"])
    assert two.get("reread_rows") == 2 and two.get("dup_rows") == 0 and two.get("dup_ids", []) == []
    assert one.get("dup_rows") == 0 and stored(token) == 6  # 1–6 都读到了；新的 91、92 在前面，这个周期读不到（gap 是 2）


def test_list_moved_then_a_real_twin_cut_into_two_segments_is_2_rereads_and_1_dup(site):
    """用例 5 的补充（第 3 种）：两段之间总数多 2，后面还有一对真重复被切在两段里：reread_rows 2、dup_rows 1。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 2, 5)
    cycle = db_now()
    one = read_leg(ACCEPT, cycle, 3)
    site["now"] = pages(token, 91, 92, 1, 2, 3, 4, 2, 5)
    two = read_leg(ACCEPT, cycle, 100, one["next_continuation"])
    assert two.get("reread_rows") == 2 and two.get("dup_rows") == 1 and two["dup_ids"] == [accept(token, 2)]
    assert stored(token) == 5


def test_unchanged_total_with_a_twin_cut_into_two_segments_is_1_dup_and_no_reread(site):
    """用例 5 的补充（第 4 种）：总数没变，一对真重复被切在两段里：dup_rows 1、reread_rows 0。"""
    token = new_token()
    site["now"] = pages(token, 1, 2, 3, 4, 2, 5)
    cycle = db_now()
    one = read_leg(ACCEPT, cycle, 3)
    two = read_leg(ACCEPT, cycle, 100, one["next_continuation"])
    assert two.get("dup_rows") == 1 and two.get("reread_rows") == 0 and one.get("dup_rows") == 0 and stored(token) == 5
