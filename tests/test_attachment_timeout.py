"""M39-R10：一个附件下不完，不许卡住整个入口。一段是从某个附件开始读的（续读位置停在它上面），到截止还没完成：记成附件缺口
（attachment_timeout，带网址和已下字节数），续读位置越过它，这一段不是 no_progress；一段读到中途碰上：照旧停在它上面，下一段从它开始。
一个附件在一个周期里最多下两次。下载用替身（一碰就到点，不出网）。"""

import json

from test_site_crawler import ATT1, ATT2, PAGE, fake_web, pages_of  # noqa: F401  同一套详情页替身

from fetch import site_crawler, transport
from fetch.sources import read_public
from store.record_models import FetchContinuation, FetchRequest

A = "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/0001.html"
B = "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/0002.html"
START = site_crawler.SITE_PROFILES["nmpa"]["start_urls"][0]


def never_finishes(monkeypatch, which=lambda url, parent: True, bytes_in=1234):
    """下载替身：which(附件网址, 所属页面) 为真的，下了 bytes_in 字节就到点（transport.Stop("deadline")），别的照常（fake_web 的替身）。"""
    real = site_crawler.download_pdf

    def download(pdf_url, parent_uuid="", **kwargs):
        if which(pdf_url, parent_uuid):
            transport.SENT["bytes"] += bytes_in
            raise transport.Stop("deadline")
        return real(pdf_url, parent_uuid=parent_uuid, **kwargs)

    monkeypatch.setattr(site_crawler, "download_pdf", download)


def cursor(**fields):
    return FetchContinuation(cursor=json.dumps({"a": 0, "p": 0, **fields}), read_count=fields.get("i", 0))


def test_attachment_timeout_a_leg_that_starts_at_the_attachment_and_cannot_finish_it_records_a_gap_and_moves_past_it(fake_web, monkeypatch):
    """(1) 一段从附件开始（续读位置 a 0、p 1：页面版本上一段已存），整段没下完：记缺口，续读位置越过它，这一段不是 no_progress。"""
    never_finishes(monkeypatch)
    got = read_public(FetchRequest(source_id="nmpa", query="by_url", source_record_ids=[PAGE], max_records=100,
                                   continuation=cursor(i=0, a=0, p=1)))
    gaps = [c for c in got["attachment_coverage"] if c["status"] == "attachment_timeout"]
    assert [(c["url"], c["bytes"]) for c in gaps] == [(ATT1, 1234)]  # 网址和已下到的字节数
    assert [c["status"] for c in got["attachment_coverage"]] == ["attachment_timeout", "not_attempted"]  # 时间用完，后面的下一段再读
    assert json.loads(got["next_continuation"]["cursor"]) == {"i": 0, "a": 1, "p": 1}  # 越过了第 1 个附件，前进了
    assert got["error"] is None and got["stop_reason"] == "deadline" and pages_of(got) == []  # 页面版本上一段已存，这一段不重存


def test_attachment_timeout_a_leg_that_meets_the_attachment_midway_stops_on_it_without_a_gap(fake_web, monkeypatch):
    """(2) 一段读到中途碰上（这一段前面读过别的东西：页面）：不记缺口，页面照存，续读位置停在这个附件上，下一段从它开始。"""
    never_finishes(monkeypatch)
    got = read_public(FetchRequest(source_id="nmpa", query="by_url", source_record_ids=[PAGE], max_records=100))
    assert [c["status"] for c in got["attachment_coverage"]] == ["not_attempted", "not_attempted"]
    assert pages_of(got) == [PAGE]  # 文章页面照常存
    assert json.loads(got["next_continuation"]["cursor"]) == {"i": 0, "a": 0, "p": 1}  # 页面存了，停在第 1 个附件上
    assert got["error"] is None


def test_attachment_timeout_the_case_of_the_test_run_chained_over_three_legs_reads_to_the_bottom(fake_web, monkeypatch):
    """(3) 测试那次的情形连起来走三段：第一段中途碰上、第二段整段没下完、第三段读到后面的条目：入口没有停成 failed，读到了底。"""
    leg = {"n": 0}
    never_finishes(monkeypatch, lambda url, parent: parent == A and (url == ATT1 or (url == ATT2 and leg["n"] == 2)))

    class Driver:
        def iter_detail_urls(self):
            yield from [A, B]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    legs, after = [], None
    while len(legs) < 8:
        leg["n"] += 1
        legs.append(read_public(FetchRequest(source_id="nmpa", query=START, max_records=100, continuation=after)))
        assert legs[-1]["error"] is None  # 没有一段是 no_progress 那样的失败
        after = legs[-1]["next_continuation"]
        if after is None:
            break
    assert len(legs) == 3 and legs[-1]["upstream_pagination_exhausted"] is True
    assert [p for leg_ in legs for p in pages_of(leg_)] == [A, B]  # 两篇文章都读到了
    gaps = [c for leg_ in legs for c in leg_["attachment_coverage"] if c["status"] == "attachment_timeout"]
    assert len(gaps) == 1 and gaps[0]["parent_record_id"] == A and gaps[0]["url"] == ATT1
    stored = [c for leg_ in legs for c in leg_["attachment_coverage"] if c["status"] == "stored"]
    assert {c["parent_record_id"] for c in stored} == {A, B} and len(stored) == 3  # A 的第 2 个附件、B 的两个附件


def test_attachment_timeout_a_download_that_finished_when_the_time_ran_out_is_stored_not_dropped_as_a_gap(fake_web, monkeypatch):
    """(4) 下完了、存的时候到点（站点慢时常见）：照样存成版本，不记缺口，存完再停；后面的附件到点没读，续读位置越过这个已存的。"""
    from types import SimpleNamespace

    clock = {"t": 1000.0}
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: clock["t"], sleep=lambda seconds: None))
    real = site_crawler.download_pdf

    def slow(pdf_url, parent_uuid="", **kwargs):
        got = real(pdf_url, parent_uuid=parent_uuid, **kwargs)
        clock["t"] += 100  # 下载花了 100 秒，这一段的截止（5 秒）早过了
        return got

    monkeypatch.setattr(site_crawler, "download_pdf", slow)
    got = read_public(FetchRequest(source_id="nmpa", query="by_url", source_record_ids=[PAGE], max_records=100, deadline_seconds=5,
                                   continuation=cursor(i=0, a=0, p=1)))
    assert [c["status"] for c in got["attachment_coverage"]] == ["stored", "not_attempted"]  # 第 1 个存上了，没有缺口
    stored = [json.loads(r.raw_content) for r in got["records"]]
    assert [s["role"] for s in stored] == ["attachment"] and stored[0]["url"] == ATT1 and stored[0]["size"] > 0
    assert json.loads(got["next_continuation"]["cursor"]) == {"i": 0, "a": 1, "p": 1} and got["error"] is None
    assert got["stop_reason"] == "deadline"
