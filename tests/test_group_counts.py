"""M47：按公司对账（回执里的公司站上数、按公司算缺口）、名单读取、港交所读取（联名公告各存一份、跳过、人民币柜台、403/412 停）、
分组来源的回填放行、回填时段、禁读标记文件。不联网、不连库：请求换成假响应，库里的数换成造好的字典。"""

import json
from datetime import datetime, timezone

import httpx
import pytest

from fetch import group_counts, listed, rate, site_crawler, transport
from fetch.projection import project_record
from fetch.sources import read_public
from store.record_models import FabricError, FetchRequest


def _company(code, name, stock_id):
    return {"code": code, "name": name, "stock_id": stock_id}


def _row(title, link, stamp="01/11/2026 08:00", headline="公告及通告"):
    return {"DATE_TIME": stamp, "STOCK_CODE": "x", "STOCK_NAME": "n", "TITLE": title, "SHORT_TEXT": headline,
            "FILE_LINK": link, "FILE_TYPE": "PDF", "FILE_INFO": "1KB", "NEWS_ID": link[-4:]}


@pytest.fixture
def hkex_web(monkeypatch, tmp_path):
    """港交所：名单是一个临时文件，列表接口按 stockId 回造好的行，PDF 下载换成写一个小文件。"""
    names = tmp_path / "listed.json"
    names.write_text(json.dumps({"version": "t1", "hkex": [
        _company("00013", "甲", 1), _company("06618", "乙", 2), _company("86618", "乙人民币", 3)]}), encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(names))
    joint = "/listedco/listconews/sehk/2026/1101/joint.pdf"
    rows = {
        1: [_row("甲的公告", "/a/1.pdf"), _row("联名公告", joint), _row("发行人刚在英文版发布", "/a/x.htm", headline="展示文件")],
        2: [_row("联名公告", joint)],
        3: [_row("联名公告", joint)],
    }
    calls = {"status": 200, "body": None}

    def get(url, params=None, **kwargs):
        calls.setdefault("asked", []).append(params["stockId"])
        if calls["status"] != 200:
            return httpx.Response(calls["status"], content=b"no", request=httpx.Request("GET", url))
        body = calls["body"] or json.dumps({"result": json.dumps(rows[params["stockId"]]), "hasNextRow": False,
                                            "recordCnt": len(rows[params["stockId"]])}).encode()
        return httpx.Response(200, content=body, request=httpx.Request("GET", url))

    def download(pdf_url, **kwargs):
        path = tmp_path / ("f" + str(abs(hash(pdf_url))))
        path.write_bytes(b"%PDF-1.4 synthetic " + pdf_url.encode())
        return {"uuid": "f", "local_path": str(path), "source_url": pdf_url, "file_ext": ".pdf", "skipped": False, "file_name": ""}

    monkeypatch.setattr(transport, "get", get)
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    monkeypatch.setattr(site_crawler, "download_pdf", download)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")
    return calls


def _pages(batch):
    return [r for r in batch["records"] if json.loads(r.raw_content)["role"] == "site_record"]


def test_hkex_reports_each_companys_site_total_and_skipped_and_stores_a_joint_announcement_once_per_company(hkex_web):
    batch = read_public(FetchRequest(source_id="hkex", query="records", max_records=100))
    counts = {c["key"]: c for c in batch["group_counts"]}
    assert (counts["00013"]["site_total"], counts["00013"]["skipped"]) == (3, 1)  # 提示语（展示文件）算跳过
    assert counts["06618"]["site_total"] == 1 and counts["06618"]["skipped"] == 0
    # 人民币柜台：不发请求，一行、站上条数 0，注明对应的港元柜台
    assert counts["86618"]["site_total"] == 0 and counts["86618"]["extra"] == {"rmb_counter_of": "06618"}
    assert 3 not in hkex_web["asked"]
    pages = _pages(batch)
    assert len(pages) == 3  # 甲 2 条（公告 + 联名）、乙 1 条（联名）
    joint = [p for p in pages if "联名" in json.loads(p.raw_content)["parsed"]["title"]]
    assert len({p.source_record_id for p in joint}) == 2  # 联名公告每家各存一份，记录号不同
    codes = sorted(project_record("hkex", p)["facts"]["extra"]["stock_code"] for p in pages)
    assert codes == ["00013", "00013", "06618"]  # 公司代码进了 facts.extra，按公司对账靠它


def test_hkex_stops_at_403_and_412_instead_of_going_on_to_the_next_company(hkex_web):
    for status in (403, 412):
        hkex_web["status"] = status
        batch = read_public(FetchRequest(source_id="hkex", query="records", max_records=100))
        assert batch["error"]["code"] == "site_refused" and batch["records"] == []
    hkex_web["status"], hkex_web["body"] = 200, b"<html>captcha</html>"
    batch = read_public(FetchRequest(source_id="hkex", query="records", max_records=100))
    assert batch["error"]["code"] == "site_refused"


def test_a_company_whose_request_fails_is_marked_unread_with_its_code(hkex_web, monkeypatch):
    hkex_web["body"] = b"not json"
    batch = read_public(FetchRequest(source_id="hkex", query="records", max_records=100))
    assert {u["group"] for u in batch["unread_items"]} >= {"00013", "06618"}
    assert all(c["key"] == "86618" for c in batch["group_counts"])  # 读不到的公司没有站上数


def test_by_group_rows_gap_is_site_total_minus_stored_minus_skipped():
    companies = [{"code": "A", "name": "甲"}, {"code": "B", "name": "乙"}, {"code": "C", "name": "丙"}, {"code": "R", "name": "人民币"}]
    groups = {"A": {"site_total": 5, "skipped": 1}, "B": {"site_total": 4, "skipped": 0},
              "R": {"site_total": 0, "skipped": 0, "extra": {"rmb_counter_of": "00001"}}}
    rows = group_counts.build_rows("hkex", companies, groups, {"C": {"u1": "读取失败"}}, {"A": 4, "B": 3})
    by = {r["code"]: r for r in rows}
    assert by["A"]["gap"] == 0 and by["B"]["gap"] == 1  # 乙少存了 1 条
    assert by["C"]["site_total"] is None and by["C"]["gap"] is None and by["C"]["unread"] == 1  # 没读到
    assert by["R"]["gap"] == 0 and by["R"]["note"] == "rmb_counter_of 00001"
    total = group_counts.totals(rows)
    assert total["gap_nonzero"] == 2 and total["gap_abs"] == 2  # 乙 1 + 没读到的丙 1
    summary = group_counts.summary("hkex", rows, "2026-12-01T00:00:00+00:00", "t1")
    assert summary["verdict"] == "short" and "code" not in summary and summary["companies"] == 4


def test_by_group_is_ok_only_when_every_company_is_zero_and_the_list_was_read_to_the_bottom():
    companies = [{"code": "A", "name": "甲"}]
    rows = group_counts.build_rows("hkex", companies, {"A": {"site_total": 2, "skipped": 0}}, {}, {"A": 2})
    assert group_counts.summary("hkex", rows, "2026-12-01", "t1")["verdict"] == "ok"
    assert group_counts.summary("hkex", rows, None, "t1")["verdict"] == "short"  # 没读到过底
    empty = group_counts.build_rows("hkex", companies, {}, {}, {})
    assert group_counts.summary("hkex", empty, None, "t1")["verdict"] == "not_read"


def test_listed_falls_back_to_the_builtin_names_and_cninfo_has_no_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv(listed.ENV, str(tmp_path / "missing.json"))
    assert listed.version() == "builtin" and len(listed.hkex_companies()) >= 183
    assert any(row["ticker"] == "HCM" for row in listed.sec_companies())
    with pytest.raises(FabricError) as caught:
        listed.cninfo_companies()
    assert caught.value.code == "listed_missing"
    given = tmp_path / "n.json"
    given.write_text(json.dumps({"version": "v9", "hkex": [_company("00002", "b", 2), _company("00001", "a", 1)],
                                 "sec": [{"ticker": "ZLAB", "cik": "1"}, "HCM"],
                                 "cninfo": [{"code": "600276", "exchange": "SSE"}, {"code": "920047", "exchange": "BSE"}]}), encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(given))
    assert listed.version() == "v9" and [c["code"] for c in listed.hkex_companies()] == ["00001", "00002"]  # 按代码排序
    assert [c["ticker"] for c in listed.sec_companies()] == ["HCM", "ZLAB"]
    assert [c["code"] for c in listed.cninfo_companies()] == ["600276"]  # 北交所不读


def test_backfill_is_allowed_for_group_sources_with_the_flag_and_the_window_and_quiet_hold_work(tmp_path, monkeypatch):
    from ops import ready, recollect

    assert recollect.backfill_supported({"request": {"source_id": "hkex"}})
    assert recollect.backfill_supported({"request": {"source_id": "hkex_reports"}})
    assert recollect.backfill_supported({"request": {"source_id": "clinicaltrials"}})
    assert not recollect.backfill_supported({"request": {"source_id": "nmpa"}})
    assert recollect.backfill_supported({"request": {"source_id": "sec_8k"}})  # M48：SEC 两个来源也是分组读取、可回填
    assert recollect.backfill_supported({"request": {"source_id": "sec_filings"}})
    monkeypatch.setitem(recollect.WINDOWS, "cninfo", (22, 7))  # 北京时间 22 点到次日 7 点

    def at(hour):  # 北京时间 hour 点（12-01）折成 UTC
        return datetime(2026, 12, 1, hour - 8, 0, tzinfo=timezone.utc) if hour >= 8 else datetime(2026, 11, 30, hour + 16, 0, tzinfo=timezone.utc)

    assert not recollect.window_open("cninfo", at(21)) and recollect.window_open("cninfo", at(22))
    assert recollect.window_open("cninfo", at(6)) and not recollect.window_open("cninfo", at(7))
    assert recollect.window_open("hkex", at(12))  # 没登记时段的来源总是在
    hold = tmp_path / "hold"
    monkeypatch.setattr(recollect, "QUIET_HOLD", hold)
    assert ready.quiet_hold() is None
    hold.write_text("")
    assert ready.quiet_hold()["error"] == "quiet_hold"
    assert ready.main(["--watch", "hkex"]) == 4  # 标记文件在：什么都不碰，退出码 4


def test_hkex_interval_is_the_larger_of_the_provisional_two_seconds_and_the_catalog_value():
    from fetch import catalog

    assert catalog.HKEX_INTERVAL >= 2.0
    assert catalog.spec("hkex").min_interval_seconds == catalog.spec("hkex_reports").min_interval_seconds == catalog.HKEX_INTERVAL
