"""SEC 8-K / 6-K 分段续读：假页面，不联网。

续读位置只记到第几家公司和这家里第几份，公共读法从这一家的第一份起重放，前面读过的要丢掉。一份 filing 要请求主文件、附件目录和
EX-99，每个请求 1 秒；回填时一家有几十份，重放用完一段的时限（120 秒），位置原地不动（no_progress，2026-12-01 sec-8k）。
读取函数把读下来的 filing 按时限缓存以后，重放不再发请求。
"""
import json

import httpx
import pytest

from fetch import rate, site_crawler, transport
from fetch.sites import sec_8k, sec_filings
from fetch.sources import read_public
from store.record_models import FetchRequest

FILINGS, REQUEST_SECONDS = 80, 1.0


class FakeSec:
    """SEC 替身：一家公司 FILINGS 份 6-K，每份主文件 + index.json + 一个 EX-99 共 3 个请求，每个请求花 REQUEST_SECONDS 秒（假时钟）；
    第 5 份转成文字后超过 1 MiB。"""

    def __init__(self, monkeypatch):
        self.now, self.requests = 1000.0, []
        monkeypatch.setattr(transport.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
        monkeypatch.setattr(transport, "get", self.get)
        self.rows = [("6-K", f"2025-{1 + n // 28:02d}-{1 + n % 28:02d}", f"0000000001-25-{n:06d}") for n in range(FILINGS)]

    def get(self, url, params=None, **_):
        self.now += REQUEST_SECONDS
        self.requests.append(url)
        if "CIK0000000001.json" in url:
            rows = sorted(self.rows, key=lambda r: r[1], reverse=True)
            body = {"name": "AAA Corp", "filings": {"recent": {
                "form": [r[0] for r in rows], "filingDate": [r[1] for r in rows], "reportDate": ["" for _ in rows],
                "accessionNumber": [r[2] for r in rows], "primaryDocument": [f"{r[2]}.htm" for r in rows],
                "items": ["" for _ in rows]}}}
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))
        if url.endswith("index.json"):
            body = {"directory": {"item": [{"name": "ex99-1.htm"}]}}
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))
        big = b"x" * 1100000 if url.endswith("0000000001-25-000005.htm") else b"press release"
        return httpx.Response(200, content=b"<html><body><p>" + big + b"</p></body></html>", request=httpx.Request("GET", url))


def drive(source_id="sec_8k"):
    """像常驻调度一样一段（30 条、120 秒）一段读到底；返回 (各段新记录的 accession, 最后一段的批)。"""
    continuation, got, batch = None, [], None
    for _ in range(40):
        batch = read_public(FetchRequest(source_id=source_id, query="records", max_records=30, deadline_seconds=120,
                                         continuation=continuation))
        got += [json.loads(r.raw_content)["parsed"]["extra"]["accessionNumber"] for r in batch["records"]]
        if (batch["error"] and batch["error"]["code"] != "items_unread") or not batch["next_continuation"]:  # 有一份读不到，接着读
            break
        before = continuation and continuation["cursor"]
        continuation = batch["next_continuation"]
        assert continuation["cursor"] != before, "续读位置没有前进"
    return got, batch


def _profile(monkeypatch, tmp_path, cache):
    api = {**sec_8k.CONFIG["api"], "tickers": [{"ticker": "AAA", "cik": 1}], "cache_dir": str(tmp_path)}
    if not cache:
        api.pop("cache_seconds", None)
    monkeypatch.setitem(site_crawler.SITE_PROFILES, "sec_8k", {**sec_8k.CONFIG, "api": api})


def test_the_8k_source_caches_filings_for_four_hours():
    assert sec_8k.CONFIG["api"]["cache_seconds"] == 4 * 3600


def test_without_the_filing_cache_replay_outgrows_the_segment_deadline_and_stalls(monkeypatch, tmp_path):
    """复现 2026-12-01 的现场：不缓存时，第 3 段起重放前面几份就用完 120 秒，位置原地不动。"""
    FakeSec(monkeypatch)
    _profile(monkeypatch, tmp_path, cache=False)
    with pytest.raises(AssertionError, match="续读位置没有前进"):
        drive()


def test_a_long_group_resumes_across_segments_and_every_filing_is_read_once(monkeypatch, tmp_path):
    fake = FakeSec(monkeypatch)
    _profile(monkeypatch, tmp_path, cache=True)
    got, last = drive()
    assert last["next_continuation"] is None and last["error"]["code"] == "items_unread"  # 读到底；只有那一份超过 1 MiB 的读不到
    assert len(got) == len(set(got)) == FILINGS - 1  # 第 5 份超过 1 MiB，没存
    # 每份只请求一次（3 个请求，超过 1 MiB 的那份也读完才知道），加 submissions 每段一个，不随段数重放
    segments = len([u for u in fake.requests if "CIK0000000001.json" in u])
    assert len(fake.requests) == FILINGS * 3 + segments


def test_an_expired_or_broken_filing_cache_is_read_again(monkeypatch, tmp_path):
    fake = FakeSec(monkeypatch)
    api = {**sec_8k.CONFIG["api"], "tickers": [{"ticker": "AAA", "cik": 1}], "per_company": 2, "daily": True,
           "cache_dir": str(tmp_path)}
    fake.rows = fake.rows[:2]
    assert len(list(sec_filings.iter_sec_filings(api))) == 2 + 2
    first = len(fake.requests)
    list(sec_filings.iter_sec_filings(api))
    assert len(fake.requests) == first + 1  # 只剩 submissions 一个请求
    for path in tmp_path.glob("*.json"):
        path.write_text("{坏的", encoding="utf-8")
    list(sec_filings.iter_sec_filings(api))
    assert len(fake.requests) == first + 1 + first  # 坏了：重读
    for path in tmp_path.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["fetched"] -= 5 * 3600
        path.write_text(json.dumps(data), encoding="utf-8")
    before = len(fake.requests)
    list(sec_filings.iter_sec_filings(api))
    assert len(fake.requests) == before + first  # 过期：重读
