"""M39-R12：翻页重叠，站点自己漏给的条目要补得回。ops/recollect.py <watch_id> --fill：对账不平时，依次换控件里别的每页条数把列表再翻一遍，
只读库里没有的，直到平。不连库、不联网：对账行、读到底的状态、每一遍的读取都换成替身。"""

import pytest
from test_entry_destinations import OTHER_SITE, OWN, POLICY, fake_web, pages_of  # noqa: F401

from fetch import coverage, site_crawler
from fetch.catalog import WATCHES
from fetch.site_crawler import read_site
from ops import recollect
from store.record_models import FetchRequest

POLICY_WATCH = next(w for w in WATCHES if w["id"] == "cde-policy")


def row(stored, skipped=6, unread=0, site=117):
    return {"site_total": site, "stored": stored, "skipped": skipped, "unread": unread}


@pytest.fixture
def stubs(monkeypatch):
    """读到过底的状态、对账行（按顺序给）、每一遍补漏（记下试了哪一档）。"""
    seen = {"rows": [], "passes": [], "state": {"bottom_reached_at": "2026-11-27T05:00:00+00:00"}}
    monkeypatch.setattr(recollect, "read_state", lambda key: seen["state"])
    monkeypatch.setattr(coverage, "row_of", lambda watch_id: seen["rows"].pop(0))

    def one_pass(watch, size):
        seen["passes"].append(size)
        return seen["answers"].get(size, {"page_size": size, "known": 110, "new": 1, "pager_overlaps": 0})

    seen["answers"] = {}
    monkeypatch.setattr(recollect, "fill_pass", one_pass)
    seen["cleared"] = []
    monkeypatch.setattr(recollect, "clear_fill_request", lambda watch: seen["cleared"].append(watch["id"]))
    return seen


def test_overlap_fill_an_entry_that_already_balances_sends_nothing_and_says_so(stubs):
    stubs["rows"] = [row(stored=111)]  # 117 = 111 + 6 + 0
    assert recollect.fill(POLICY_WATCH) == ({"watch_id": "cde-policy", "fill": [], "balanced": True}, 0) and stubs["passes"] == []


def test_overlap_fill_refuses_what_it_cannot_fill_and_does_not_chase_an_entry_with_more_than_the_site_has(stubs, monkeypatch):
    nmpa = next(w for w in WATCHES if w["id"] == "nmpa-ggtg")  # 网址规律翻页、没有每页条数控件
    assert recollect.fill(nmpa) == ({"error": "fill_unsupported", "watch_id": "nmpa-ggtg"}, 2)
    xxgk = next(w for w in WATCHES if w["id"] == "cde-xxgk-1")  # 表格类（列表数据直读）
    assert recollect.fill(xxgk)[0]["error"] == "fill_unsupported"
    stubs["state"] = {}  # 没读到过底
    assert recollect.fill(POLICY_WATCH)[0]["error"] == "fill_unsupported"
    stubs["state"] = {"bottom_reached_at": "2026-11-27T05:00:00+00:00"}
    stubs["rows"] = [row(stored=115)]  # 有着落的 121 比站上 117 多：站上撤了条目，不是漏，不发请求
    last, code = recollect.fill(POLICY_WATCH)
    assert (last["fill"], last["balanced"], code) == ([], False, 1) and stubs["passes"] == []


def test_overlap_fill_tries_the_other_page_sizes_from_large_to_small_and_stops_when_it_balances(stubs):
    stubs["rows"] = [row(stored=110), row(stored=110), row(stored=111)]  # 开头不平；试完 40 还差；试完 30 平了
    stubs["answers"] = {40: {"page_size": 40, "skipped": "pager_capped", "error": "pager_capped"}}
    last, code = recollect.fill(POLICY_WATCH)
    assert stubs["passes"] == [40, 30]  # 平常读的 50 不再试；从大到小；平了就停，20、10 不试
    assert code == 0 and last["balanced"] is True and [item["page_size"] for item in last["fill"]] == [40, 30]
    assert last["fill"][1] == {"page_size": 30, "known": 110, "new": 1, "pager_overlaps": 0}


def test_overlap_fill_every_size_tried_and_still_short_is_reported_not_balanced_with_a_failing_exit_code(stubs):
    stubs["rows"] = [row(stored=110)] * 5
    last, code = recollect.fill(POLICY_WATCH)
    assert stubs["passes"] == [40, 30, 20, 10] and last["balanced"] is False and code == 1


def test_overlap_fill_the_sizes_come_from_the_control_without_the_usual_one_and_zdyz_has_its_own():
    from fetch.site_profiles import SITE_PROFILES

    assert recollect.fill_sizes(SITE_PROFILES["cde"]) == [40, 30, 20, 10]  # 平常读 50
    assert recollect.fill_sizes(SITE_PROFILES["cde_zdyz"])[0] == 90 and 10 not in recollect.fill_sizes(SITE_PROFILES["cde_zdyz"])


def test_overlap_fill_a_row_already_in_the_database_is_counted_and_not_read_again(fake_web, monkeypatch):
    """补漏的一遍：库里已有这个入口现行记录的行不读正文、只记数（fill_known）；没有的照常读、照常存。"""
    class Driver:
        total = 2

        def iter_detail_urls(self):
            yield from [OWN, OTHER_SITE, "https://www.cde.org.cn/main/policy/view/new"]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    monkeypatch.setattr(site_crawler, "_stored_page", lambda site, url, entry: url == OWN)
    got = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100, fill=True, page_size=40))
    assert pages_of(got) == ["https://www.cde.org.cn/main/policy/view/new"] and got["fill_known"] == 1 and got["rows_listed"] == 3
    assert got["skipped_items"] == [{"url": OTHER_SITE, "reason": "off_site_link"}]  # 别站的照常记
    plain = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100))
    assert plain["fill_known"] is None and len(pages_of(plain)) == 2  # 平常的读法不看库里有没有


def test_overlap_fill_the_request_carries_the_page_size_and_neither_goes_into_the_plan_key():
    from fetch import source_refresh

    plain = source_refresh.SourceWatch.model_validate(POLICY_WATCH)
    filled = source_refresh.SourceWatch.model_validate({**POLICY_WATCH, "request": {**POLICY_WATCH["request"], "page_size": 40, "fill": True}})
    assert source_refresh._key(plain) == source_refresh._key(filled)  # 补漏不换计划状态
    assert filled.request.page_size == 40 and filled.request.fill is True and plain.request.fill is False


def test_after_the_passes_the_fill_request_is_handed_back_to_the_daily_read(stubs):
    """12-02 目录集：最后一遍失败，状态里留着补漏的请求，日常调度拿它重试。补完（平没平、失败没失败）都要交还。"""
    stubs["rows"] += [row(100), row(100), row(100), row(100), row(100), row(100), row(100), row(100), row(100), row(100)]
    recollect.fill(POLICY_WATCH)
    assert stubs["cleared"] == ["cde-policy"]
