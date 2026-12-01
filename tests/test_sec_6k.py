"""M48：SEC 8-K 加 6-K（含修订件）、2024-01-01 起、每家站上份数和历史分片、日常只取最新 5 份、超过 1 MiB 才算"读不到"、名单带 CIK
不再取代码对照表、被站点拒绝立即停。用罐头响应，不联网。"""
import json

import httpx
import pytest

from fetch import group_counts, transport
from fetch.sites import sec_8k, sec_filings
from store.record_models import FabricError, GroupInfo, GroupStart, ItemUnreadable

HTML = b"<html><body><p>Item 7.01 Press release.</p></body></html>"


def _table(rows):
    """[(form, filingDate, accession)] → submissions 里的一张表（按列）。"""
    return {"form": [r[0] for r in rows], "filingDate": [r[1] for r in rows], "reportDate": ["" for _ in rows],
            "accessionNumber": [r[2] for r in rows], "primaryDocument": [f"{r[2]}.htm" for r in rows], "items": ["" for _ in rows]}


@pytest.fixture
def sec(monkeypatch):
    """transport.get 的罐头：submissions、一个历史分片、各份 filing 的主文件和 index.json。"""
    sent = []
    recent = _table([("6-K", "2026-03-01", "a-26-3"), ("8-K/A", "2025-06-01", "a-25-2"), ("10-K", "2025-05-01", "a-25-1"),
                     ("6-K", "2024-08-01", "a-24-2")])
    shard = _table([("6-K", "2024-02-01", "a-24-1"), ("6-K", "2023-12-01", "a-23-9")])  # 最后一份在 2024-01-01 以前
    answers = {
        "company_tickers.json": {"0": {"cik_str": 1, "ticker": "AAA", "title": "AAA Corp"}},
        "CIK0000000001.json": {"name": "AAA Corp", "filings": {"recent": recent, "files": [
            {"name": "CIK0000000001-submissions-001.json", "filingFrom": "2023-01-01", "filingTo": "2024-03-01"},
            {"name": "CIK0000000001-submissions-002.json", "filingFrom": "2020-01-01", "filingTo": "2022-12-31"}]}},
        "submissions-001.json": shard,
        "index.json": {"directory": {"item": [{"name": "ex99-1.htm"}, {"name": "d123ex991.htm"}, {"name": "ex101.htm"}, {"name": "x.pdf"}]}},
        ".htm": HTML,
    }

    def get(url, params=None, **_):
        sent.append(url)
        for key, body in answers.items():
            if key in url:
                kind = {"json": body} if isinstance(body, (dict, list)) else {"content": body}
                return httpx.Response(200, request=httpx.Request("GET", url), **kind)
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(transport, "get", get)
    return sent, answers


def _api(**more):
    return {**sec_8k.CONFIG["api"], "tickers": ["AAA"], "cache_seconds": 0, **more}  # 不缓存：各条测试互不影响


def test_the_8k_source_reads_6k_and_amendments_since_2024_and_not_other_forms():
    api = sec_8k.CONFIG["api"]
    assert api["forms"] == ["8-K", "6-K"] and api["since"] == "2024-01-01" and api["per_company"] == 5
    assert sec_8k.CONFIG["name"] == "SEC EDGAR 临时公告（8-K、6-K）"


def test_the_site_total_counts_both_forms_incl_amendments_and_reads_the_history_shard_when_recent_does_not_reach_back(sec):
    sent, _ = sec
    out = list(sec_filings.iter_sec_filings(_api()))
    assert out[0] == GroupStart(0)
    info = out[1]
    assert isinstance(info, GroupInfo) and (info.key, info.name, info.site_total) == ("AAA", "AAA Corp", 4)
    # 6-K 2026-03、8-K/A 2025-06、6-K 2024-08（最近清单里）+ 分片里 2024-02；10-K 不要；分片里 2023-12 早于 2024-01-01 不要
    assert [r["extra"]["form"] for r in out[2:]] == ["6-K", "8-K/A", "6-K", "6-K"]
    assert any("submissions-001.json" in url for url in sent) and not any("submissions-002.json" in url for url in sent)


def test_the_6k_press_release_exhibits_are_taken_and_the_ticker_is_in_extra(sec):
    out = list(sec_filings.iter_sec_filings(_api()))
    body = out[2]["markdown"]
    assert "Exhibit 99 (d123ex991.htm)" in body and "Exhibit 99 (ex99-1.htm)" in body and "ex101" not in body
    assert out[2]["extra"]["ticker"] == "AAA" and out[2]["extra"]["cik"] == "1"


def test_daily_takes_only_the_newest_five_and_a_backfill_takes_all_while_the_site_total_is_always_complete(sec):
    sent, answers = sec
    rows = [("6-K", f"2025-{m:02d}-01", f"b-{m}") for m in range(1, 12)]
    answers["CIK0000000001.json"] = {"filings": {"recent": _table(rows)}}
    daily = list(sec_filings.iter_sec_filings(_api(daily=True)))
    assert daily[1].site_total == 11 and len(daily) == 2 + 5
    assert len(list(sec_filings.iter_sec_filings(_api()))) == 2 + 11


def test_a_cik_in_the_list_means_no_ticker_table_request_and_a_missing_one_is_unread_with_its_code(sec):
    sent, _ = sec
    list(sec_filings.iter_sec_filings(_api(tickers=[{"ticker": "AAA", "cik": 1}])))
    assert not any("company_tickers" in url for url in sent)
    out = list(sec_filings.iter_sec_filings(_api(tickers=["ZZZ"])))
    assert isinstance(out[1], ItemUnreadable) and out[1].group == "ZZZ" and len(out) == 2


def test_an_oversized_filing_is_unread_with_the_1mib_reason_and_another_failure_is_a_gap_with_its_reason(sec):
    sent, answers = sec
    rest = dict(answers)
    answers.clear()
    answers["a-26-3.htm"] = b"<p>" + b"x" * 1100000 + b"</p>"  # 先匹配它，再是别的
    answers.update(rest)
    out = list(sec_filings.iter_sec_filings(_api()))
    big = next(i for i in out if isinstance(i, ItemUnreadable))
    assert "1 MiB" in big.reason and big.group == "AAA"
    del answers[".htm"], answers["a-26-3.htm"]  # 其余的主文件都 404
    failed = [i for i in sec_filings.iter_sec_filings(_api()) if isinstance(i, ItemUnreadable)]
    assert failed and all("取不到" in i.reason and "1 MiB" not in i.reason for i in failed)


def test_oversize_balances_the_count_but_another_failure_stays_a_gap():
    companies = [{"code": "AAA", "name": "A"}]
    groups = {"AAA": {"site_total": 4, "skipped": 0}}
    unread = {"AAA": {"u1": "filing 转成文字后 9 字，超过单条 1 MiB 上限，没有存", "u2": "SEC filing 取不到：HTTPStatusError"}}
    row = group_counts.build_rows("sec_8k", companies, groups, unread, {"AAA": 2})[0]
    assert (row["unread"], row["fetch_failed"], row["gap"]) == (1, 1, 1)  # 4 − 已存 2 − 超过 1 MiB 的 1 = 1：那份取不到的是缺口
    assert group_counts.build_rows("sec_8k", companies, groups, {}, {"AAA": 4})[0]["gap"] == 0


def test_a_refusing_site_stops_the_read(monkeypatch):
    monkeypatch.setattr(transport, "get", lambda url, **_: httpx.Response(403, request=httpx.Request("GET", url)))
    with pytest.raises(FabricError) as caught:
        list(sec_filings.iter_sec_filings(_api(tickers=[{"ticker": "AAA", "cik": 1}])))
    assert caught.value.code == "site_refused"


def test_official_counts_one_submissions_request_per_company(sec):
    sent, _ = sec
    assert sec_filings.official_site_total(_api()) == 4
    assert json.dumps(sent).count("CIK0000000001.json") == 1
