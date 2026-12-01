"""ops/reclean_source.py 在真实 PostgreSQL 上（隔离 schema）：登记平台页面先用“没有联系人规则的旧清洗”洗一遍，
再补洗——追加第二次清洗、旧行保留、读取取新正文、索引重排只给改了的版本、预演不写、重跑不重复。不联网。"""

import json
import re
from datetime import datetime, timezone

from integration_records import pg, pg_engine  # noqa: F401  -- 复用隔离库夹具
from sqlalchemy import text

from clean import clean_stage, clean_text
from ops import reclean_source
from store import records as store
from store.record_models import ArchiveRecord, FetchRequest

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
FUTURE = "2999-01-01 00:00:00+00"
PAGE = ("# 某试验\n\n**登记号**: CTR20240001\n\n**申请人联系人**: 测试联系人\n\n**联系人姓名**: 测试联系人\n\n"
        "**联系人Email**: test@example.invalid\n\n**试验目的**: 评价安全性\n")
CLEAN_PAGE = "# 某试验\n\n**登记号**: CTR20240002\n\n**试验目的**: 评价有效性\n"


def ctr_page(markdown, key):
    url = "https://www.chinadrugtrials.org.cn/clinicaltrials.searchlistdetail.dhtml?id=" + key
    raw = json.dumps({"schema_version": "datafabric.web_capture.v1", "role": "web_capture", "site": "cde_ctr", "url": url,
                      "html_sha256": "0" * 64, "html": "<html></html>",
                      "parsed": {"title": "试验", "publish_date": "2026-11-01", "markdown": markdown,
                                 "parse_method": "css_extract", "extra": {}},
                      "attachments": []}, ensure_ascii=False, sort_keys=True)
    run, _ = store.create_fetch(FetchRequest(source_id="cde_ctr", query="by_url", source_record_ids=[url]), key)
    store.job_input(run.id, run.attempt)
    return store.finish_fetch(run.id, run.attempt, {
        "records": [ArchiveRecord(source_record_id=url, record_kind="document", raw_content=raw)],
        "complete": False, "upstream_pagination_exhausted": True, "stop_reason": "upstream_exhausted",
        "requests": 1, "bytes": len(raw), "source_total": None, "error": None,
    }).version_ids[0]


def clean_rows(pg, version_id):
    with pg.begin() as conn:
        return [dict(r) for r in conn.execute(text(
            "SELECT attempt,text,warnings FROM derived_clean_text WHERE version_id=:v AND processor_version=:pv "
            "ORDER BY attempt"), {"v": version_id, "pv": clean_text.PROCESSOR_VERSION}).mappings()]


def old_cleaned(pg, monkeypatch):
    """旧代码洗的：联系人规则不生效（版本号不升、清洗段不重洗的那种状态）。"""
    stale, fresh = ctr_page(PAGE, "rc-stale"), ctr_page(CLEAN_PAGE, "rc-fresh")
    with monkeypatch.context() as old_code:
        old_code.setattr(clean_text, "_CTR_CONTACT", re.compile(r"(?!x)x"))
        old_code.setattr(clean_text, "_CTR_VALUE", re.compile(r"(?!x)x"))  # 邮箱、电话规则也还没有
        assert clean_stage.process(batch=50)["profiled"] == 2
    return stale, fresh


def test_reclean_appends_a_second_clean_text_and_requeues_only_the_changed_version(pg, monkeypatch):
    stale, fresh = old_cleaned(pg, monkeypatch)
    assert reclean_source.contact_lines("cde_ctr", clean_rows(pg, stale)[0]["text"]) == 3
    queued = []
    import store.index_publication as ip
    monkeypatch.setattr(ip, "enqueue_versions", lambda conn, ids, **kw: queued.append(list(ids)) or len(ids))
    lines = []
    dry = reclean_source.run("cde_ctr", FUTURE, apply=False, batch=1, limit=None, sample=5, out=lines.append)
    assert dry["totals"]["candidates"] == 2 and dry["totals"]["rewritten"] == 1 and dry["totals"]["unchanged"] == 1
    assert dry["totals"]["contact_before"] == 1 and dry["totals"]["contact_after"] == 0
    assert len(lines) == 2 and len(dry["sample"]) == 1 and dry["sample"][0]["contact_lines"] == [3, 0]
    assert "CTR2024" not in json.dumps(dry) and "测试联系人" not in json.dumps(dry)  # 不打印正文
    assert len(clean_rows(pg, stale)) == 1 and queued == []  # 预演不写、不排索引

    done = reclean_source.run("cde_ctr", FUTURE, apply=True, batch=200, limit=None, sample=0, out=lambda s: None)
    assert done["totals"]["rewritten"] == 1 and queued == [[stale]]
    old, new = clean_rows(pg, stale)
    assert (old["attempt"], new["attempt"]) == (1, 2)
    assert reclean_source.contact_lines("cde_ctr", old["text"]) == 3  # 旧行保留
    assert reclean_source.contact_lines("cde_ctr", new["text"]) == 0 and "CTR20240001" in new["text"]
    assert any(w.startswith("excluded_by_rule") for w in new["warnings"])
    assert len(clean_rows(pg, fresh)) == 1  # 没带联系人的版本一行不动
    got = clean_stage.for_versions("cde_ctr", False, [stale], "current", NOW())["versions"][stale]
    assert got["clean"]["text"] == new["text"]  # 读取取最新一次
    assert [i["value"] for i in got["identifiers"] if i["kind"] == "ctr" and i["value"] == "CTR20240001"][:1] \
        == ["CTR20240001"]

    again = reclean_source.run("cde_ctr", FUTURE, apply=True, batch=200, limit=None, sample=0, out=lambda s: None)
    assert again["totals"]["rewritten"] == 0 and len(clean_rows(pg, stale)) == 2  # 重跑不重复


def test_only_versions_cleaned_before_the_cutoff_are_chosen_and_a_limit_stops_early(pg, monkeypatch):
    stale, _ = old_cleaned(pg, monkeypatch)
    none = reclean_source.run("cde_ctr", "2000-01-01 00:00:00+00", apply=False, batch=200, limit=None, sample=5,
                              out=lambda s: None)
    assert none["totals"]["candidates"] == 0
    one = reclean_source.run("cde_ctr", FUTURE, apply=False, batch=200, limit=1, sample=5, out=lambda s: None)
    assert one["totals"]["candidates"] == 1
    other = reclean_source.run("nmpa", FUTURE, apply=False, batch=200, limit=None, sample=5, out=lambda s: None)
    assert other["totals"]["candidates"] == 0  # 别的来源不碰
