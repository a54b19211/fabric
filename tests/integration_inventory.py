"""M55 真库测试：fetch/inventory.py 的 SQL（日期、最新 20 条、详情、键路径、写快照、读快照）在隔离库上跑，造的数据几行版本。

怎么跑（不进平常的整目录单测，文件名不是 test_ 开头）：连接串指向一个隔离库（fabric_check，或临时建的 fabric_ 开头的库），
正式库（fabric）一律拒绝，每个用例都报错（不是跳过），一行都不写：
  FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest -o addopts= -q -p no:cacheprovider tests/integration_inventory.py
"""

import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from fetch import inventory
from store import records

SOURCE = "clinicaltrials"  # 隔离库的 fabric_sources 里本来就有的来源（版本表有外键指向它）
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_database_only():
    name = make_url(os.environ.get("DATAFABRIC_DATABASE_URL", "")).database
    if not name or not name.startswith("fabric_") or name == "fabric_old":
        pytest.fail("这个测试只许连隔离库（fabric_check 或 fabric_ 开头的临时库）；正式库不碰", pytrace=False)
    with records.fabric_engine().begin() as conn:
        conn.execute(text("TRUNCATE fabric_inventory_watch, fabric_inventory_sample, fabric_versions CASCADE"))


def put(conn, n, record_id, payload, replaced=None, seq=None):
    """直接插一个版本（payload 是 jsonb），不走存版本的接口。"""
    vid = f"{n:064x}"
    conn.execute(text(
        "INSERT INTO fabric_versions (version_id, source_id, is_demo, source_record_id, record_kind, first_seen_at, received_at, "
        "published_seq, payload, replaced_by) VALUES (:v, :s, false, :r, 'trial', now(), now(), :q, CAST(:p AS jsonb), :rb)"),
        {"v": vid, "s": SOURCE, "r": record_id, "q": seq or n, "p": json.dumps(payload), "rb": replaced})
    return vid


def trial(updated, title="", **facts):
    return {"title": title, "source_url": "https://x/" + (title or "t"), "clean_text": "正文" * 400, "raw_content": "{}",
            "source_published_at": None, "source_updated_at": {"value": updated, "precision": "day"} if updated else None,
            "facts": {"trial_id": "NCT00000001", "official_title": "Official", **facts}}


def seed(conn, count=25):
    for i in range(1, count + 1):
        put(conn, i, f"NCT{i:08d}", trial(f"2026-11-{i:02d}" if i <= 28 else None, title="" if i % 2 else f"T{i}"))
    put(conn, 900, "NCT-old", trial("2026-11-30"), replaced="f" * 64)  # 换了新版的不算
    put(conn, 901, "NCT00000001#attachment1", trial("2026-11-30", title="附件"))  # 附件不算
    put(conn, 902, "NCT-undated", trial(None, title="没日期"))  # 排最后


def test_newest_twenty_by_date_and_undated_last():
    with records.fabric_engine().begin() as conn:
        seed(conn)
    got = inventory.newest(records.fabric_engine(), SOURCE, ["source_updated_at"], True)
    assert len(got) == 20
    assert [r["d"] for r in got[:3]] == ["2026-11-25", "2026-11-24", "2026-11-23"]
    assert all(r["d"] for r in got)  # 25 个有日期的已经够 20 条，没日期的排在后面进不来
    assert not [r for r in got if r["version_id"].strip() in (f"{900:064x}", f"{901:064x}")]


def test_spans_and_year_range():
    with records.fabric_engine().begin() as conn:
        put(conn, 1, "a", trial("2015-03-01"))
        put(conn, 2, "b", trial("2026-11-20"))
        put(conn, 3, "c", trial("0001-01-01"))  # 年份不在范围内，不算
        put(conn, 4, "d", trial("garbage"))
    got = inventory.spans(records.fabric_engine(), SOURCE, ["source_updated_at"], 2026)
    assert list(got.values()) == [("2015-03-01", "2026-11-20")]


def test_details_body_untitled_trial_and_attachments():
    with records.fabric_engine().begin() as conn:
        first = put(conn, 1, "NCT00000001", {**trial("2026-11-01"), "facts": {"trial_id": "NCT00000001", "official_title": "Official",
                                              "attachment_record_ids": ["https://x/f/a.pdf", "https://x/f/b.pdf"]}})
        put(conn, 2, "https://x/f/a.pdf", {**trial(None, title="附件甲"), "facts": {}})
    got = inventory.details(records.fabric_engine(), SOURCE, [first])[first]
    assert len(got["body"]) == 500 and inventory.title_of(got) == "NCT00000001 Official"
    assert got["attachment_names"] == ["附件甲", "b.pdf"]  # 查不到标题的附件用文件名


def test_record_keys_from_one_row_have_facts_and_three_outer_keys():
    with records.fabric_engine().begin() as conn:
        vid = put(conn, 1, "a", trial("2026-11-01", design_info={"allocation": "RANDOMIZED"}))
    keys = inventory.first_keys(records.fabric_engine(), vid)
    assert "facts.design_info.allocation" in keys and "source_updated_at" in keys and "raw_content" not in keys


def test_write_read_and_keep_previous_samples_when_none():
    watch = {"watch_id": "w1", "source_id": SOURCE, "tier": "must", "scheduled": True, "plates_version": "p", "state": None,
             "verdict": "ok", "stored": 3, "site_total": 3, "gap": 0, "earliest_date": "2015", "latest_date": "2026-11-01",
             "last_success_at": None, "bottom_reached_at": None, "record_keys": ["facts.a"], "source_seq": 5, "snapshot_at": NOW}
    sample = {"watch_id": "w1", "rank": 1, "version_id": "a" * 64, "title": "标题", "dated": "2026-11-01", "url": "https://x",
              "body_head": "正文", "attachments": ["甲"]}
    engine = records.fabric_engine()
    inventory.write_snapshot(engine, {"watches": [watch], "samples": {"w1": [sample]}})
    inventory.write_snapshot(engine, {"watches": [{**watch, "stored": 4}], "samples": {"w1": None}})  # 样例没取到：保留
    got = inventory.read()
    assert got["watches"][0]["stored"] == 4 and got["samples"][0]["title"] == "标题" and got["snapshot_at"].startswith("2026-12-01")
    assert inventory.previous_totals(engine) == {"w1": 3}
    inventory.write_snapshot(engine, {"watches": [], "samples": {}})  # 名单里没有的入口，行和样例都删
    assert inventory.read()["watches"] == [] and inventory.read()["samples"] == []
    assert uuid.uuid4()  # 保持 uuid 导入被用到（造数据以后要用）


# ——小窗看表（fetch/inventory_rows.py）——

from fetch import inventory_rows, source_refresh  # noqa: E402
from store.record_models import FabricError  # noqa: E402


def entry_of(plan):
    return next(w.request.query for w in source_refresh.catalog_watches() if w.id == plan)


def walk(plans, paths):
    """一页一页翻到头，返回所有页的行（页数、每页行数一起看）。"""
    cursor, pages = None, []
    while True:
        got = inventory_rows.page(plans, paths, cursor)
        pages.append(got["rows"])
        cursor = got["cursor"]
        if cursor is None or len(pages) > 20:
            return pages


def test_rows_page_newest_first_by_keyset_without_gaps_or_repeats():
    with records.fabric_engine().begin() as conn:
        for i in range(1, 131):
            put(conn, i, f"NCT{i:08d}", trial("2026-11-01", title=f"T{i}", trial_id=f"NCT{i:08d}"))
        put(conn, 900, "NCT-old", trial("2026-11-01"), replaced="f" * 64, seq=900)  # 换了新版的不出现
        put(conn, 901, "NCT00000001#attachment1", trial("2026-11-01"), seq=901)  # 附件不出现
    pages = walk(["ct-drug-trials"], ["facts.trial_id", "source_url"])
    assert [len(p) for p in pages] == [50, 50, 30]
    seqs = [r["seq"] for p in pages for r in p]
    assert seqs == list(range(130, 0, -1))  # 新的在前，不漏不重
    assert pages[0][0]["cells"]["facts.trial_id"]["text"] == "NCT00000130" and pages[0][0]["url"] == "https://x/T130"


def test_rows_filter_by_entry_when_plans_share_a_source():
    mine, other = entry_of("cde-xxgk-2"), entry_of("cde-xxgk-1")
    with records.fabric_engine().begin() as conn:
        for i in range(1, 601):
            row = {**trial("2026-11-01", title=f"C{i}"), "entry": mine if i % 5 == 0 else other}
            conn.execute(text(
                "INSERT INTO fabric_versions (version_id, source_id, is_demo, source_record_id, record_kind, first_seen_at, received_at, "
                "published_seq, payload) VALUES (:v, 'cde_xxgk', false, :r, 'document', now(), now(), :q, CAST(:p AS jsonb))"),
                {"v": f"{i + 5000:064x}", "r": f"R{i}", "q": i, "p": json.dumps(row)})
    pages = walk(["cde-xxgk-2"], ["source_url"])
    seqs = [r["seq"] for p in pages for r in p]
    assert seqs == [i for i in range(600, 0, -1) if i % 5 == 0]  # 只有这个入口的 120 条，新的在前，不漏不重
    assert [len(p) for p in pages][:2] == [50, 50]


def test_rows_of_a_column_over_several_sources_merge_newest_first():
    with records.fabric_engine().begin() as conn:
        for source, base in (("clinicaltrials", 0), ("who_don", 1000)):
            for i in range(1, 31):
                conn.execute(text(
                    "INSERT INTO fabric_versions (version_id, source_id, is_demo, source_record_id, record_kind, first_seen_at, received_at, "
                    "published_seq, payload) VALUES (:v, :s, false, :r, 'document', now(), now() - (:age || ' seconds')::interval, :q, '{}'::jsonb)"),
                    {"v": f"{base + i + 7000:064x}", "s": source, "r": f"{source}{i}", "q": i, "age": str((31 - i) * 2 + (0 if source == "who_don" else 1))})
    got = walk(["ct-drug-trials", "who-recent"], [])
    stamps = [r["received_at"] for p in got for r in p]
    assert len(stamps) == 60 and stamps == sorted(stamps, reverse=True)  # 两个来源合起来，按采到的时间新的在前，一条不少


def test_value_gives_the_whole_text_and_bad_paths_are_refused():
    with records.fabric_engine().begin() as conn:
        vid = put(conn, 1, "NCT1", trial("2026-11-01", official_title="长" * 5000))
    assert len(inventory_rows.value(vid, "facts.official_title")["text"]) == 5000
    row = inventory_rows.page(["ct-drug-trials"], ["facts.official_title"])["rows"][0]["cells"]["facts.official_title"]
    assert row["long"] and len(row["text"]) == inventory_rows.CELL and row["length"] == 5000
    for bad in ("payload", "facts", "facts.a'b", "raw_content", "facts..x"):
        with pytest.raises(FabricError):
            inventory_rows.page(["ct-drug-trials"], [bad])
