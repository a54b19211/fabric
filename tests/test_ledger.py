"""采集资产总账（ops/ledger.py）和行政杂项打标（fetch/admin_notice.py）：不连库，只测纯函数和人写的两张表。"""

import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetch import admin_notice
from fetch.catalog import WATCHES

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ledger", ROOT / "ops" / "ledger.py")
ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ledger)
NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)


def test_admin_notices_of_the_review_centre_are_tagged_and_drug_news_is_not():
    for title in ("国家药品监督管理局药品审评中心2026年度聘用制人员公开招聘（第二批）面试公告", "药审中心党支部召开预备党员转正大会",
                  "国家药品监督管理局药品审评中心2024年度部门决算公开", "药审中心拟录用工作人员公示公告"):
        assert admin_notice.is_admin_notice("cde", title), title
    for title in ("关于公开征求《化学仿制药参比制剂遴选申请资料要求（征求意见稿）》意见的通知",
                  "《健康成年志愿者首次临床试验药物最大推荐起始剂量的估算指导原则》等18项指导原则已发布"):
        assert not admin_notice.is_admin_notice("cde", title), title
    assert not admin_notice.is_admin_notice("pubmed", "公开招聘") and not admin_notice.is_admin_notice("cde", None)
    assert admin_notice.regex_sql("cde") and admin_notice.regex_sql("pubmed") is None


def test_the_domain_table_covers_every_collected_source_and_names_only_known_domains_and_directions():
    table = json.loads((ROOT / "fetch" / "source_domains.json").read_text(encoding="utf-8"))
    mapped = {m["source"] for m in table["sources"]}
    assert {w["request"]["source_id"] for w in WATCHES} <= mapped
    assert set(table["domain_questions"]) == set(table["domains"]) and len(table["questions"]) == 38
    for m in table["sources"]:
        assert set(m["domains"]) <= set(table["domains"]) and set(m["pharmacy"]) <= set(table["pharmacy"]), m["source"]
        assert all(1 <= q <= 38 for q in m["questions"]) and m["name"]
        assert not m.get("duplicate_of") or m["duplicate_of"] in mapped


def test_a_domain_only_counts_its_own_questions_and_duplicates_add_nothing():
    mapping = {"domains": ["产业", "科研"], "pharmacy": ["药理"], "domain_questions": {"产业": [1, 7], "科研": [27, 32]},
               "questions": {str(i): f"问题{i}" for i in range(1, 39)}, "not_by_source": {"16": "靠逐句核查"},
               "sources": [{"source": "a", "name": "甲", "domains": ["产业", "科研"], "questions": [1, 27, 35], "pharmacy": ["药理"]},
                           {"source": "b", "name": "甲整包", "duplicate_of": "a", "domains": ["产业"], "questions": [2], "pharmacy": []},
                           {"source": "h", "name": "历史", "separate": True, "domains": ["科研"], "questions": [28], "pharmacy": []}]}
    got = ledger.domain_table(mapping, {"a": 10, "b": 10, "h": 99}, {"a": 3})
    assert got["by_domain"]["产业"]["questions"] == [1] and got["by_domain"]["科研"]["questions"] == [27, 28]
    assert got["by_domain"]["产业"]["net"] == 10 and got["by_domain"]["科研"]["net"] == 10  # 单列的历史表不加
    assert 2 in got["questions_without_source"] and 16 not in got["questions_without_source"] and 35 in got["questions_without_source"]


def test_rate_and_eta_from_log_points():
    points = [(NOW - timedelta(hours=2), {"cur": "100"}), (NOW - timedelta(hours=1), {"cur": "110"}), (NOW, {"cur": "120"})]
    per_hour, cur, _ = ledger.rate_of(points)
    assert cur == 120 and round(per_hour) == 10
    assert ledger.eta_text(None, per_hour, NOW) == "总量不知道，估不出"
    assert ledger.eta_text(0, per_hour, NOW) == "已到头"
    assert ledger.eta_text(50, per_hour, NOW).startswith("约 5 小时后")
    assert ledger.eta_text(50, 0, NOW).startswith("这几小时没往前走")


def test_log_facts_counts_errors_of_the_last_day_only(tmp_path):
    log = tmp_path / "a.log"
    old, new = (NOW - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"), (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    log.write_text(f"{old}.1 | ERROR | x\n[{new}] ERROR: timeout\n{new}.2 | INFO | list page=7\n{new}.3 | INFO | step=1 error=None\n",
                   encoding="utf-8")
    facts = ledger.log_facts(str(log), r"page=(?P<cur>\d+)", json.loads((ROOT / "ops" / "ledger_tasks.json").read_text(encoding="utf-8"))["error_pattern"], NOW)
    assert facts["errors_24h"] == 1 and facts["points"][-1][1]["cur"] == "7"


def test_the_status_card_is_five_chinese_columns_without_internal_ids():
    led = {"generated_at": NOW.isoformat(), "red": ["正文清洗失败 1 份"],
           "originals": {"net": 602483, "total_versions": 733650, "attachments": 50645, "replaced": 2180, "package_duplicates": 78482,
                         "new_24h": 5, "registry_history": {"rows": 802767, "trials": 587191, "first": "2024-03", "last": "2026-06"}},
           "long_tasks": [{"name": "港交所公告回填", "alive": True, "progress": "第 111 家 / 共 183 家", "rate": "每小时约 10 家", "eta": "约 7 小时后", "red": []}],
           "cleaning": {"core_pending": 7584, "attachments_total": 50505, "attachments_parsed": 22237, "skipped_procedural": 20544,
                        "unclean": 190, "waiting_for_attachments": 28290, "admin_tagged": {"cde": {"tagged": 404, "total": 4297}}},
           "atlas": {"counts": {"kinds": {"trial": 225711, "drug": 106819}}, "by_source": {"ok": True, "exported_at": "2026-12-02T16:08:33+00:00", "records": {"clinicaltrials": 225711}}},
           "knowledge_base": {"indexed_total": 0, "indexed": {}}, "not_in_atlas": [{"source": "arxiv", "name": "arXiv", "net": 500}],
           "domains": ledger.domain_table(json.loads((ROOT / "fetch" / "source_domains.json").read_text(encoding="utf-8")), {"clinicaltrials": 1}, {})}
    card = ledger.card(led)
    assert [c["title"] for c in card["columns"]] == ["净主文档", "运行中的长任务", "清洗和附件解析", "下游消费", "供给六大领域"]
    words = json.dumps(card["columns"], ensure_ascii=False)
    assert "60.2 万" in words and "还没做到" in words and "404" in words
    assert not re.search(r"\b(clinicaltrials|europe_pmc|cde_ctr|watch_id|source_id)\b", words)
    md = ledger.markdown({**led, "reconciliation": {"snapshot_at": None, "must_ok": 30, "must_total": 32, "coverage_day": "2026-12-02"},
                          "cleaning": {**led["cleaning"], "docs_total": 1, "clean_failed": 0, "attachments_failed_out": 0, "attachments": []},
                          "originals": {**led["originals"], "current": 1, "sources": []}})
    assert "【红灯】正文清洗失败 1 份" in md and "## ⑤" in md and "还没做到" in md


def _cninfo_task(tmp_path):
    return {"name": "巨潮", "match": ["cninfo_by_list.py"], "list_glob": str(tmp_path / "lists" / "*.txt"),
            "log_glob": str(tmp_path / "run-*.log"), "window_hours": [22, 7]}


CFG = {"error_pattern": "Traceback", "stale_minutes": 30}
IN_WINDOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)  # 北京 12-04 00:00


def test_cninfo_without_a_list_waits_for_it_and_is_not_red(tmp_path):
    out = ledger.task_cninfo(_cninfo_task(tmp_path), CFG, {}, IN_WINDOW, {})
    assert out["progress"].startswith("等名单") and out["red"] == []


def test_cninfo_with_a_list_is_red_when_the_by_list_run_is_not_running_in_the_window(tmp_path):
    import os

    (tmp_path / "lists").mkdir()
    (tmp_path / "lists" / "key30.txt").write_text("600276\n", encoding="utf-8")
    task = _cninfo_task(tmp_path)
    assert ledger.task_cninfo(task, CFG, {}, IN_WINDOW, {})["red"] == ["有名单，名单补采还没跑过"]
    log = tmp_path / "run-20261203.log"
    log.write_text('{"companies": 30, "read": 30, "skipped_done": 0, "unresolved": [], "new": 812, "stopped": "outside_window"}\n',
                   encoding="utf-8")
    old = (IN_WINDOW - timedelta(hours=17)).timestamp()
    os.utime(log, (old, old))
    out = ledger.task_cninfo(task, CFG, {}, IN_WINDOW, {})
    assert out["red"] == ["现在在读取时段里，名单补采没在跑"] and "到点停" in out["progress"]
    running = ledger.task_cninfo(task, CFG, {1: "python ops/cninfo_by_list.py /data/reference/cninfo-lists/key30.txt"}, IN_WINDOW, {})
    assert running["alive"] and running["red"] == []
