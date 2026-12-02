"""M55：家底页每日快照（fetch/inventory.py、ops/inventory.py、接口）。不连库、不出网：库查询换成桩，官方请求换成桩。
真库上的 SQL 在 tests/integration_inventory.py（隔离库）。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import OperationalError

from fetch import coverage, inventory, plates, source_refresh
from store import records

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def coverage_rows(**stored):
    """每个计划一行对账（只填快照要用的几项）；stored 里给的入口有数，其余是 0 且 not_read。"""
    rows = []
    for watch in source_refresh.catalog_watches():
        n = stored.get(watch.id.replace("-", "_"), 0)
        rows.append({"watch_id": watch.id, "tier": plates.tier_of(watch.id), "state": "idle" if n else None, "site_total": None,
                     "stored": n, "dup_rows": None, "skipped": None, "unread": None, "gap": None, "bottom_reached_at": None,
                     "last_success_at": None, "verdict": "unknown" if n else "not_read"})
    return rows


@pytest.fixture
def stubbed(monkeypatch):
    """库换成桩：对账表固定，库查询（_run）按语句内容给固定行；记下执行过的语句。"""
    seen = []
    monkeypatch.setattr(coverage, "table", lambda official=False: (coverage_rows(ct_drug_trials=7, fda_crl=3), {}))
    monkeypatch.setattr(records, "fabric_engine", lambda: object())

    def run(engine, sql, params, timeout=None):
        seen.append(sql)
        if "ORDER BY published_seq DESC LIMIT 1" in sql:
            return [{"published_seq": 100}]
        if "min(d)" in sql:
            return [{"entry": None, "lo": "2015-01-01", "hi": "2026-11-20"}]
        if "row_number()" in sql:
            return [{"version_id": "a" * 64, "entry": None, "d": "2026-11-20"}, {"version_id": "b" * 64, "entry": None, "d": None}]
        if "SELECT version_id, source_record_id" in sql:
            return [{"version_id": "a" * 64, "source_record_id": "NCT1", "title": "", "url": "https://x/NCT1", "body": "简介",
                     "trial_id": "NCT1", "official_title": "A study", "attachments": None, "entry": None, "d": "2026-11-20",
                     "received_at": NOW},
                    {"version_id": "b" * 64, "source_record_id": "r2", "title": "有标题", "url": "https://x/r2", "body": None,
                     "trial_id": None, "official_title": None, "attachments": ["https://x/f/a.pdf"], "entry": None, "d": None,
                     "received_at": NOW}]
        if "SELECT source_record_id, payload->>'title'" in sql:
            return [{"source_record_id": "https://x/f/a.pdf", "title": "附件一"}]
        if "payload - 'raw_content'" in sql:
            return [{"p": {"facts": {"trial_id": "NCT1", "design_info": {"allocation": "R"}}, "source_url": "u", "title": "t",
                           "first_seen_at": "2026-11-01", "fingerprint": "zz"}}]
        return []

    monkeypatch.setattr(inventory, "_run", run)
    return seen


def test_snapshot_numbers_are_the_coverage_numbers(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    by_id = {row["watch_id"]: row for row in snap["watches"]}
    assert len(by_id) == len(source_refresh.catalog_watches())
    assert by_id["ct-drug-trials"]["stored"] == 7 and by_id["fda-crl"]["stored"] == 3
    assert sum(row["stored"] for row in snap["watches"]) == 10  # 对账的 stored 原样，没有另数
    assert by_id["hkex"]["stored"] == 0 and by_id["hkex"]["verdict"] == "not_read"
    assert by_id["ct-drug-trials"]["scheduled"] is True and by_id["hkex"]["scheduled"] is False  # 默认只调度必采档
    assert by_id["ct-drug-trials"]["earliest_date"] == "2015-01-01" and by_id["hkex"]["earliest_date"] is None
    assert by_id["ct-drug-trials"]["source_seq"] == 100  # 先记序号再对账：轻数从这个序号往后数


def test_samples_untitled_trial_and_attachment_names(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    first, second = snap["samples"]["ct-drug-trials"]
    assert first["title"] == "NCT1 A study" and first["rank"] == 1 and first["body_head"] == "简介"
    assert second["title"] == "有标题" and second["attachments"] == ["附件一"] and second["dated"] is None
    assert snap["samples"]["hkex"] == []  # 没有数的入口没有样例，也不是 None


def test_record_keys_only_facts_plus_three_outer_keys(stubbed):
    snap = inventory.build_snapshot(official=False, now=NOW)
    keys = {row["watch_id"]: row["record_keys"] for row in snap["watches"]}["ct-drug-trials"]
    assert "facts.trial_id" in keys and "facts.design_info.allocation" in keys
    assert {"source_url", "first_seen_at"} <= set(keys) and "source_updated_at" not in keys  # 没值的不记
    assert not [k for k in keys if k.split(".")[0] not in ("facts", "source_url", "first_seen_at", "source_updated_at")]


def test_a_timeout_falls_back_to_insert_order_and_never_blanks(monkeypatch, stubbed):
    inner = inventory._run

    def run(engine, sql, params, timeout=None):
        if "min(d)" in sql or "row_number()" in sql:
            raise OperationalError("select", {}, Exception("canceling statement due to statement timeout"))
        if "ORDER BY published_seq DESC LIMIT :k" in sql:
            return [{"version_id": "a" * 64, "entry": None}]
        return inner(engine, sql, params, timeout)

    monkeypatch.setattr(inventory, "_run", run)
    snap = inventory.build_snapshot(official=False, now=NOW)
    by_id = {row["watch_id"]: row for row in snap["watches"]}
    assert by_id["ct-drug-trials"]["earliest_date"] is None  # 日期留空，页面用清单里的字
    assert [s["dated"] for s in snap["samples"]["ct-drug-trials"]] == [None] and snap["samples"]["ct-drug-trials"][0]["title"]
    assert {e["step"] for e in snap["errors"]} == {"spans", "samples"}


def test_official_total_failure_reuses_last_total_and_never_invents(stubbed):
    row = lambda: [r for r in coverage_rows(ct_drug_trials=7, fda_enforcement=2) if r["watch_id"] in inventory.API_WATCHES]  # noqa: E731
    watches = {w.id: w for w in source_refresh.catalog_watches()}
    got = inventory.official_totals(row(), watches, {"ct-drug-trials": 10}, ask=lambda watch: None)
    by_id = {r["watch_id"]: r for r in got}
    assert by_id["ct-drug-trials"]["site_total"] == 10 and by_id["ct-drug-trials"]["gap"] == 3  # 沿用上次，差 = 10 − 7
    assert by_id["fda-enforcement"]["site_total"] is None and by_id["fda-enforcement"]["gap"] is None  # 从来没有过：留空
    asked = []
    got = inventory.official_totals(row(), watches, {}, ask=lambda watch: asked.append(watch.id) or 7)
    assert asked == ["ct-drug-trials", "fda-enforcement"]  # 各 1 个请求
    assert {r["watch_id"]: r["gap"] for r in got}["ct-drug-trials"] == 0


def test_the_rules_file_puts_the_trial_exception_on_its_row():
    assert inventory.date_fields(["ct-drug-trials"]) == ["source_updated_at"]
    assert inventory.date_fields(["cde-work", "cde-policy"]) == ["source_published_at", "event_time"]
    assert "source_updated_at" in inventory.date_sql(["source_updated_at"])


def test_failed_write_leaves_the_old_snapshot(monkeypatch):
    class Boom:
        def begin(self):
            raise RuntimeError("no db")

    with pytest.raises(RuntimeError):
        inventory.write_snapshot(Boom(), {"watches": [], "samples": {}})


def test_inventory_route_is_registered_and_read_only():
    from api.main import app

    routes = {(r.path, tuple(sorted(r.methods))) for r in app.routes if hasattr(r, "methods")}
    assert ("/api/fabric/collection/inventory", ("GET",)) in routes
    mine = {(p, m) for p, m in routes if p.startswith("/api/fabric/collection/inventory")}
    assert {m for _, ms in mine for m in ms} == {"GET"} and len(mine) == 4  # 快照、轻数、看表、点开全文：只有读，没有写


# ——跟着采集走的轻数（fetch/inventory_live.py）——


@pytest.fixture
def live_world(monkeypatch):
    """快照表里有 clinicaltrials（起点序号 100，对账 7 条）和 cde_xxgk 两个计划（起点 50）；库查询按语句内容给固定行，数一数各问了几次。"""
    from fetch import inventory_live as live

    asked = {"n": 0, "mode": "ok"}
    live._cache.update(at=0.0, value=None)
    live._last.clear()
    monkeypatch.setattr(records, "fabric_engine", lambda: object())
    base = [{"watch_id": "ct-drug-trials", "source_id": "clinicaltrials", "stored": 7, "source_seq": 100},
            {"watch_id": "cde-xxgk-1", "source_id": "cde_xxgk", "stored": 5, "source_seq": 50},
            {"watch_id": "cde-xxgk-2", "source_id": "cde_xxgk", "stored": 9, "source_seq": 50}]

    def run(engine, sql, params, timeout=None):
        asked["n"] += 1
        assert timeout in ("2s", live.TOTALS_TIMEOUT), "每条轻查询 2 秒超时（多计划来源的总数两分钟一次，20 秒）"
        if asked["mode"] == "timeout" and "fabric_inventory_watch" not in sql:
            raise OperationalError("select", {}, Exception("canceling statement due to statement timeout"))
        if "fabric_inventory_watch" in sql:
            return base
        if "ORDER BY published_seq DESC LIMIT 1" in sql:
            return [{"seq": 130 if params["s"] == "clinicaltrials" else 60, "received_at": NOW, "age": 30.0,
                     "entry": "https://www.cde.org.cn/main/xxgk/listpage/4b5255eb0a84820cef4ca3e8b6bbe20c"}]
        if "count(*) AS n FROM fabric_versions v" in sql:
            return [{"n": 3}]
        if "SELECT source_id, count(*) AS n" in sql:
            return [{"source_id": "clinicaltrials", "n": 110}, {"source_id": "cde_xxgk", "n": 14}]
        if "GROUP BY 1" in sql:
            return [{"entry": "https://www.cde.org.cn/main/xxgk/listpage/4b5255eb0a84820cef4ca3e8b6bbe20c", "n": 4}]
        if "SELECT version_id FROM fabric_versions" in sql:
            return [{"version_id": "a" * 64}]
        if "SELECT version_id, source_record_id" in sql:
            return [{"version_id": "a" * 64, "source_record_id": "r", "title": "标题", "url": "https://x", "body": "正文", "trial_id": None,
                     "official_title": None, "attachments": None, "entry": None, "d": "2026-11-30", "received_at": NOW}]
        return []

    monkeypatch.setattr(inventory, "_run", run)
    return live, asked


def test_live_counts_are_the_snapshot_plus_what_came_after(live_world):
    live, asked = live_world
    got = live.live(force=True)
    ct, cde = got["sources"]["clinicaltrials"], got["sources"]["cde_xxgk"]
    assert ct["added"] == {"ct-drug-trials": 3}  # 序号从 100 到 130：新出现 3 条
    assert cde["added"]["cde-xxgk-2"] == 4 and cde["added"]["cde-xxgk-1"] == 0 and sum(cde["added"].values()) == 4  # 几个计划共用一个来源：按入口拆
    assert ct["total"] == 110 and ct["whole"] is True and cde["total"] == 14 and cde["whole"] is False  # 12-02: the current total of the source
    assert ct["samples"][0]["title"] == "标题" and ct["newest_at"] and ct["collecting_plan"] == "ct-drug-trials"
    assert cde["collecting_plan"] == "cde-xxgk-2"  # 最新一条的入口就是正在采的那个


def test_live_asks_the_database_once_a_minute_however_many_look(live_world):
    live, asked = live_world
    live.live(force=True)
    after_first = asked["n"]
    for _ in range(50):
        live.live()
    assert asked["n"] == after_first  # 60 秒内同一份，不再问库


def test_live_timeout_keeps_the_last_value_with_its_time(live_world):
    live, asked = live_world
    first = live.live(force=True)
    asked["mode"] = "timeout"
    second = live.live(force=True)
    ct1, ct2 = first["sources"]["clinicaltrials"], second["sources"]["clinicaltrials"]
    assert ct2["added"] == ct1["added"] and ct2["added_as_of"] == ct1["added_as_of"]  # 沿用上一次，时刻还是上一次的
    assert ct2["samples"] == ct1["samples"] and ct2["samples_as_of"] == ct1["samples_as_of"]


def test_live_never_read_and_timing_out_is_none_not_a_made_up_number(live_world):
    live, asked = live_world
    asked["mode"] = "timeout"
    got = live.live(force=True)
    ct = got["sources"]["clinicaltrials"]
    assert ct["added"] is None and ct["samples"] == [] and ct["newest_at"] is None


def test_live_too_many_new_rows_are_not_split_by_entry(live_world, monkeypatch):
    live, asked = live_world
    monkeypatch.setattr(live, "CAP", 4)  # 新行数到了上限：不拆入口，这一轮这些计划是 None（沿用上一次）
    got = live.live(force=True)
    assert set(got["sources"]["cde_xxgk"]["added"].values()) == {None}


def test_read_gives_the_dead_link_note_only_for_a_complete_entry_that_has_dead_links(monkeypatch):
    base = {"scheduled": True, "plates_version": "v", "state": "idle", "stored": 1, "site_total": 1, "gap": 0, "earliest_date": None,
            "latest_date": None, "last_success_at": None, "bottom_reached_at": None, "record_keys": [], "source_seq": 1,
            "snapshot_at": NOW, "tier": "must"}
    rows = [{**base, "watch_id": "cde-work", "source_id": "cde", "verdict": "ok"},
            {**base, "watch_id": "cde-policy", "source_id": "cde", "verdict": "ok"}]
    monkeypatch.setattr(records, "fabric_engine", lambda: object())
    monkeypatch.setattr(inventory, "_run", lambda engine, sql, params, timeout=None: rows if "fabric_inventory_watch" in sql else [])
    got = {w["watch_id"]: w for w in inventory.read()["watches"]}
    assert got["cde-work"]["note"] == "采齐，另有 4 篇站上死链" and got["cde-work"]["dead_links"] == 4
    assert "note" not in got["cde-policy"] and got["cde-policy"]["dead_links"] == 0
    rows[0] = {**rows[0], "verdict": "short"}
    assert "note" not in {w["watch_id"]: w for w in inventory.read()["watches"]}["cde-work"]


def test_read_counts_each_topic_row_by_itself_and_the_rows_add_up(monkeypatch):
    """12-02 起 europe_pmc 的 6 个专题行各是自己的数（入口剥掉时间窗后按专题数），stored_share 等于 stored，合计就是各行相加。"""
    from fetch.catalog import WATCHES

    base = {"scheduled": True, "plates_version": "v", "state": "idle", "site_total": None, "gap": None, "earliest_date": None,
            "latest_date": None, "last_success_at": None, "bottom_reached_at": None, "record_keys": [], "source_seq": 1,
            "snapshot_at": NOW, "tier": "must", "verdict": "ok"}
    epmc = [w["id"] for w in WATCHES if w["request"]["source_id"] == "europe_pmc"]
    counts = (629, 3039, 361, 2614, 2151, 1876)
    rows = [{**base, "watch_id": w, "source_id": "europe_pmc", "stored": n} for w, n in zip(epmc, counts)]
    rows += [{**base, "watch_id": "cde-work", "source_id": "cde", "stored": 7}]
    monkeypatch.setattr(records, "fabric_engine", lambda: object())
    monkeypatch.setattr(inventory, "_run", lambda engine, sql, params, timeout=None: rows if "fabric_inventory_watch" in sql else [])
    got = inventory.read()
    by = {w["watch_id"]: w for w in got["watches"]}
    assert len(epmc) == 6 and all(by[w]["stored_basis"] is None and by[w]["stored_share"] == by[w]["stored"] for w in epmc)
    assert by["cde-work"]["stored_basis"] is None and by["cde-work"]["stored_share"] == 7
    assert got["stored_total"] == 10670 + 7 and sum(w["stored_share"] for w in got["watches"]) == 10677


def test_live_says_per_plan_whether_a_run_is_active_and_whether_it_is_in_the_scheduler_list(monkeypatch):
    from fetch import inventory_live as live, source_refresh

    watches = source_refresh.catalog_watches()[:2]
    first_key = source_refresh._key(watches[0])
    monkeypatch.setattr(inventory, "_run", lambda engine, sql, params, timeout=None: [{"watch_key": first_key, "active": True}])
    monkeypatch.delenv("DATAFABRIC_WATCHES", raising=False)
    got = live.run_states(object(), watches)
    assert got[watches[0].id] == {"active_run": True, "in_schedule": None}  # 名单取不到：None，只按活动的运行分
    assert got[watches[1].id]["active_run"] is False  # 状态里没有活动的运行
    monkeypatch.setenv("DATAFABRIC_WATCHES", "[]")
    assert live.run_states(object(), watches)[watches[0].id]["in_schedule"] is False


def test_two_nmpa_files_with_their_own_url_as_entry_are_filed_under_the_policy_explanations_entry():
    """12-02: the entry key of two 药你知道 files is their own address; the rule files them under nmpa-zhcjd (no data changed)."""
    from fetch import reconcile

    sql = reconcile.entry_sql()
    assert "20231016102642185.html" in sql and "20231025143201178.html" in sql
    assert all(entry == "https://www.nmpa.gov.cn/yaopin/ypzhcjd/index.html" for _, entry in reconcile.ENTRY_ALIASES)
    assert any(w.id == "nmpa-zhcjd" and w.request.query == reconcile.ENTRY_ALIASES[0][1] for w in source_refresh.catalog_watches())


def test_live_gives_the_current_total_of_every_source_in_one_grouped_query(monkeypatch):
    from fetch import inventory_live as live

    asked = []
    monkeypatch.setattr(inventory, "_run", lambda engine, sql, params, timeout=None: asked.append(sql) or [{"source_id": "nmpa", "n": 504}, {"source_id": "pubmed", "n": 8126}])
    assert live.source_totals(object()) == {"nmpa": 504, "pubmed": 8126} and len(asked) == 1 and "GROUP BY 1" in asked[0]


def test_live_still_says_the_topic_searches_belong_whole_to_their_plans(monkeypatch):
    """12-02: europe_pmc is counted by topic now, but every record belongs to one of its 6 plans, so the light layer
    keeps whole=True and the radar shows the column as the current source total (not the nightly rows)."""
    from fetch import inventory_live as live

    rows = [{"watch_id": "epmc-phase3", "source_id": "europe_pmc", "stored": 3039, "source_seq": 5},
            {"watch_id": "nmpa-ggtg", "source_id": "nmpa", "stored": 7, "source_seq": 5}]
    monkeypatch.setattr(records, "fabric_engine", lambda: object())
    monkeypatch.setattr(inventory, "_run", lambda engine, sql, params, timeout=None: rows if "fabric_inventory_watch" in sql else [])
    monkeypatch.setattr(live, "run_states", lambda engine, watches: {})
    monkeypatch.setattr(live, "source_totals", lambda engine: {"europe_pmc": 10670, "nmpa": 13796})
    monkeypatch.setattr(live, "one_source", lambda engine, source_id, group, seq, deadline: {"added": {}})
    got = live.compute()["sources"]
    assert got["europe_pmc"]["whole"] is True and got["europe_pmc"]["total"] == 10670 and got["nmpa"]["whole"] is False
