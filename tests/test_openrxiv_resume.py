"""bioRxiv / medRxiv 分段续读：假页面，不联网。

接口读取函数没有可恢复的游标，每一段都从头重放到续读位置；重放要重新请求前面各天的页面，位置越往后越慢，
超过一段的时限（120 秒）就卡在原地（no_progress）。读取函数把每天的页面按时限缓存起来以后，重放不再发请求。
"""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fetch import rate, transport
from fetch.sites import biorxiv
from fetch.sources import read_public
from store.record_models import FetchRequest

PAGE_ROWS, REQUEST_SECONDS, PER_DAY, DAYS = 30, 8.0, 250, 14


class FakeApi:
    """接口替身：每天 PER_DAY 条新篇加 PER_DAY/10 条前一天那些篇的改版，一页 30 条，每个请求花 REQUEST_SECONDS 秒（假时钟）。"""

    def __init__(self, monkeypatch):
        self.now, self.requests = 1000.0, []
        monkeypatch.setattr(transport.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
        monkeypatch.setattr(transport, "get", self.get)
        self.today = datetime.now(timezone.utc).date()

    def rows(self, day):
        age = (self.today - datetime.fromisoformat(day).date()).days
        out = [{"doi": f"10.1101/{age}.{i}", "title": f"T{age}.{i}", "abstract": "A", "date": day, "version": "1"}
               for i in range(PER_DAY)]
        # 另有 25 行是前一天（更老的那天）某些篇的改版：这一天里它是最新版，更老那天的旧版要被丢掉
        return out + [{"doi": f"10.1101/{age + 1}.{i}", "title": "rev", "abstract": "B", "date": day, "version": "2"}
                      for i in range(0, PER_DAY, 10)]

    def get(self, url, params=None, **_):
        self.now += REQUEST_SECONDS
        self.requests.append(url)
        parts = url.split("/details/")[1].split("/")
        day, cursor = parts[1], int(parts[3])
        rows = self.rows(day)
        body = {"messages": [{"total": len(rows)}], "collection": rows[cursor:cursor + PAGE_ROWS]}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))


def drive(api, source_id="biorxiv"):
    """像常驻调度一样一段一段读到底；返回 (各段新记录的 doi, 最后一段的批)。"""
    continuation, got, batch = None, [], None
    for _ in range(80):
        batch = read_public(FetchRequest(source_id=source_id, query="records", max_records=100, deadline_seconds=120,
                                         continuation=continuation))
        got += [json.loads(r.raw_content)["parsed"]["extra"]["doi"] for r in batch["records"]]
        if batch["error"] or not batch["next_continuation"]:
            break
        before = continuation and continuation["cursor"]
        continuation = batch["next_continuation"]
        assert continuation["cursor"] != before, "续读位置没有前进"
    return got, batch


def test_a_long_read_resumes_across_segments_and_stops_at_the_bottom_of_the_window(monkeypatch, tmp_path):
    api = FakeApi(monkeypatch)
    monkeypatch.setitem(biorxiv.CONFIG["api"], "cache_dir", str(tmp_path))
    from fetch import site_crawler
    monkeypatch.setitem(site_crawler.SITE_PROFILES, "biorxiv", biorxiv.CONFIG)
    got, last = drive(api)
    assert last["error"] is None and last["upstream_pagination_exhausted"]  # 读到窗口底，停得住
    # 每篇只给一次（改版给最新版）：14 天各 250 篇，加最老一天里 25 条改版的那 25 篇（它们的旧版在窗口外）
    assert len(got) == len(set(got)) == DAYS * PER_DAY + PER_DAY // 10
    assert {"10.1101/0.1", "10.1101/13.1", "10.1101/14.10"} <= set(got)
    # 每天的页面只请求一次，不随段数重放（275 行、一页 30 行 = 10 页，14 天）
    assert len(api.requests) == DAYS * 10


def test_without_the_day_cache_replay_outgrows_the_segment_deadline_and_stalls(monkeypatch, tmp_path):
    """复现 2026-12-01 的现场：不缓存时，重放要重新请求前面各天，第 2 天起一段读不完重放就到时限，位置原地不动。"""
    api = FakeApi(monkeypatch)
    monkeypatch.setitem(biorxiv.CONFIG["api"], "cache_seconds", 0)
    from fetch import site_crawler
    monkeypatch.setitem(site_crawler.SITE_PROFILES, "biorxiv", biorxiv.CONFIG)
    with pytest.raises(AssertionError, match="续读位置没有前进"):
        drive(api)


def test_an_expired_or_broken_day_cache_is_read_again(monkeypatch, tmp_path):
    api = FakeApi(monkeypatch)
    config = {"server": "biorxiv", "days": 1, "cache_seconds": 3600, "cache_dir": str(tmp_path)}
    day = api.today.isoformat()
    assert len(list(biorxiv.iter_openrxiv(config))) == PER_DAY + PER_DAY // 10 and len(api.requests) == 10
    list(biorxiv.iter_openrxiv(config))
    assert len(api.requests) == 10  # 缓存里有，不再请求
    path = tmp_path / f"biorxiv-{day}.json"
    path.write_text("{坏的", encoding="utf-8")
    list(biorxiv.iter_openrxiv(config))
    assert len(api.requests) == 20  # 坏了：重读，并重新存
    data = json.loads(path.read_text(encoding="utf-8"))
    data["fetched"] -= 7200
    path.write_text(json.dumps(data), encoding="utf-8")
    list(biorxiv.iter_openrxiv(config))
    assert len(api.requests) == 30
