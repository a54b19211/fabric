"""M39-R7：站上重复的行按整个周期算。一对重复行被续读切在两段里，第二段认得出、记 1 行，对账仍然是平的；上一周期存的旧版本在新周期
读到不算重复；续读自己造成的重读（续读那一页的前半页）、读取方没读到的行都不记。不连库、不联网：浏览器、库里的查询都换成替身。"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from fetch import coverage, json_list, site_crawler
from fetch.json_list import JsonListDriver
from fetch.site_crawler import read_site
from fetch.site_profiles import SITE_PROFILES
from store.record_models import DupRow, FetchContinuation, FetchRequest

URL = "https://www.cde.org.cn/main/xxgk/listpage/9f9c74c73e0f8f56a8bfbc646055026d"
CYCLE = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)


def row(n):
    return {"companys": "某药业", "createdate": "2026-02-03", "acceptidCODE": f"e{n}", "acceptid": f"CXSS26000{n:02d}",
            "drgnamecn": "某片", "drugtype": "化药", "applytype": "新药"}


def pages(size, *numbers):
    """站上的列表：numbers 是各行（数字相同的行各栏完全相同），size 行一页。"""
    rows = [row(n) for n in numbers]
    count = -(-len(rows) // size)
    return [{"records": rows[i * size:(i + 1) * size], "pages": count, "current": i + 1, "total": len(rows)}
            for i in range(count)]


def fake_driver(monkeypatch, listing, size):
    """JsonListDriver，浏览器换成替身：从续读位置所在的页起，一页一页交；前面的页只给占位（和真的 _crawl 一样）。"""
    monkeypatch.setattr(json_list, "PAGE_SIZE", str(size))

    def make(site, profile, query):
        driver = JsonListDriver(site, profile, query)

        def crawl(emit, resume_at):
            skip = resume_at // size
            driver.total = sum(len(page["records"]) for page in listing)
            if skip and not emit([None] * (skip * size)):
                return
            later = iter(listing[skip + 1:])
            driver._read_pages(emit, listing[skip], skip + 1, lambda: next(later))

        driver._crawl = crawl
        return driver

    monkeypatch.setattr(site_crawler, "make_driver", make)


def run(monkeypatch, records):
    """读一个周期，每段最多读 records 条，一段一段读到底。库里的查询换成替身：只认这个周期前面几段读到的记录号（每段读完记进去）；
    上一周期存在库里的不在其中，不算。返回各段的读取结果。"""
    seen = set()
    monkeypatch.setattr(site_crawler, "_earlier_in_cycle", lambda site, rid, fields, query, since, cursor: rid in seen)
    request = FetchRequest(source_id="cde_xxgk", query=URL, max_records=records, deadline_seconds=60, cycle_started_at=CYCLE)
    legs = []
    while True:
        got = read_site(request)
        assert got["error"] is None
        legs.append(got)
        seen.update(record.source_record_id for record in got["records"])
        if not got["next_continuation"]:
            return legs
        request = request.model_copy(update={"continuation": FetchContinuation(**got["next_continuation"])})


def stored_ids(legs):
    return {record.source_record_id for leg in legs for record in leg["records"]}


def test_dup_across_segments_pair_cut_into_two_segments_is_counted_once_and_the_table_balances(monkeypatch):
    """站上 6 行：第 4 行是第 1 行的重复。每段读 2 条，第 1、2 行在第一段，第 4 行在第二段：一段之内认不出，周期里认得出。"""
    fake_driver(monkeypatch, pages(2, 1, 2, 3, 1, 4, 5), 2)
    legs = run(monkeypatch, records=2)
    dups = [leg["dup_rows"] for leg in legs]
    assert len(legs) >= 2 and dups[0] == 0 and sum(dups) == 1, dups  # 只在读到孪生行的那一段记 1 次，不重复记、不漏记
    assert [id_ for leg in legs for id_ in leg["dup_ids"]] == ["CXSS2600001"]
    assert len(stored_ids(legs)) == 5  # 站上 6 行，并掉 1 行重复，库里 5 条
    plate = {"tier": "must", "total_from": "site", "tolerance": 0}
    state = {"state": "idle", "source_total": 6, "bottom_reached_at": "2026-11-27T09:00:00+00:00"}
    line = coverage.build_row("cde-xxgk-1", plate, state, len(stored_ids(legs)),
                              {"dup_rows": sum(dups), "skipped": 0, "unread": 0})
    assert line["site_total"] == line["stored"] + line["dup_rows"] + line["skipped"] and line["gap"] == 0
    assert line["verdict"] == "ok"


def test_dup_across_segments_one_record_per_segment_still_counts_the_pair_once(monkeypatch):
    fake_driver(monkeypatch, pages(2, 1, 2, 3, 1, 4, 5), 2)
    legs = run(monkeypatch, records=1)  # 每段只读 1 条：续读位置在页中间，续读那一页的前半页是重读
    assert sum(leg["dup_rows"] for leg in legs) == 1 and len(stored_ids(legs)) == 5


def test_dup_across_segments_old_cycle_version_is_not_a_dup(monkeypatch):
    """上一周期存过第 1 行；新周期里它只读到一次（列表里没有它的孪生行）：库里有它，但不是这个周期前面几段读到的，不算重复。"""
    fake_driver(monkeypatch, pages(2, 1, 2, 3, 4, 5, 6), 2)
    legs = run(monkeypatch, records=2)  # 替身只认这个周期读到的，第 1 行在上一周期存的，不在其中
    assert sum(leg["dup_rows"] for leg in legs) == 0 and len(stored_ids(legs)) == 6


def test_dup_across_segments_pair_in_one_segment_is_counted_by_the_driver_once(monkeypatch):
    fake_driver(monkeypatch, pages(2, 1, 1, 2, 3, 4, 5), 2)
    legs = run(monkeypatch, records=50)
    assert [leg["dup_rows"] for leg in legs] == [1] and legs[0]["dup_ids"] == ["CXSS2600001"]


def test_dup_across_segments_resumed_page_reread_part_is_not_counted_again(monkeypatch):
    """续读位置在一页的中间，这一页前半页上一段读过：前半页里有一对重复行，上一段记过了，这一段重读到它们不记第二遍。
    每页 3 行：第 2 页是 [第 4 行, 第 4 行的重复, 第 5 行]；上一段额度用完在第 5 行（第 6 个位置）上。"""
    fake_driver(monkeypatch, pages(3, 1, 2, 3, 4, 4, 5), 3)
    legs = run(monkeypatch, records=4)
    assert [leg["dup_rows"] for leg in legs] == [1, 0] and len(stored_ids(legs)) == 5


def test_dup_across_segments_a_row_the_reader_did_not_reach_is_not_counted(monkeypatch):
    """驱动翻出了一整页，读取方额度用完、没读到这一页里的重复行：这一段不记，下一段重读到它才记。"""
    fake_driver(monkeypatch, pages(3, 1, 2, 3, 4, 5, 5), 3)
    legs = run(monkeypatch, records=3)  # 第一段读第 1 页的 3 条；第 2 页被翻出来了，第 6 行（第 5 行的重复）还没读到
    assert [leg["dup_rows"] for leg in legs] == [0, 1] and len(stored_ids(legs)) == 5


def test_dup_across_segments_a_dup_row_keeps_its_place_in_the_row_order(monkeypatch):
    """重复行占一个位置：续读位置的"第几条"是站上真实的行序，不是存下来的条数。"""
    fake_driver(monkeypatch, pages(2, 1, 1, 2, 3, 4, 5), 2)
    request = FetchRequest(source_id="cde_xxgk", query=URL, max_records=2, deadline_seconds=60)
    got = read_site(request)  # 第 1 行存、第 2 行是重复、第 3 行存，第 4 行额度用完
    assert json.loads(got["next_continuation"]["cursor"])["i"] == 3 and got["dup_rows"] == 1


def test_dup_across_segments_driver_marks_the_dup_row_and_counts_nothing_itself():
    driver = JsonListDriver("cde_xxgk", SITE_PROFILES["cde_xxgk"], URL)
    first, second = driver._record(row(1)), driver._record(row(1))
    assert first is not None and second == DupRow("CXSS2600001")
    assert (driver.dup_rows, driver.dup_ids) == (0, [])  # 计数是读取方读到这一行时记的


def test_dup_across_segments_lookup_is_by_identity_fields_cycle_start_and_another_segment(monkeypatch):
    """库里的查询：身份、各栏、周期开始的时间、续读位置不同的另一段（同一段重试读到的不算）；没配库不查。"""
    asked = []

    class Conn:
        def execute(self, statement, params=None):
            asked.append((str(statement), params))
            return SimpleNamespace(first=lambda: (1,))

    class Engine:
        def begin(self):
            return self

        def __enter__(self):
            return Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(site_crawler, "_fabric_reader", lambda: Engine())
    assert site_crawler._earlier_in_cycle("cde_xxgk", "u1", {"受理号": "X"}, URL, CYCLE, "c1") is True
    sql, params = asked[-1]
    assert params == {"s": "cde_xxgk", "id": "u1", "fields": json.dumps({"受理号": "X"}, ensure_ascii=False), "q": URL,
                      "since": CYCLE, "cursor": "c1"}
    assert "created_at >= :since" in sql and "IS DISTINCT FROM" in sql and "version_ids @>" in sql
    assert "replaced_by IS NULL" in sql and "state IN ('completed', 'partial')" in sql
    monkeypatch.setattr(site_crawler, "_fabric_reader", lambda: None)
    assert site_crawler._earlier_in_cycle("cde_xxgk", "u1", {}, URL, CYCLE, None) is False


def test_dup_across_segments_only_json_list_with_a_cycle_start_looks_in_the_database(monkeypatch):
    asked = []
    monkeypatch.setattr(site_crawler, "_earlier_in_cycle", lambda *args: asked.append(args) or True)
    parsed = {"uuid": "u1", "structured_data": {"fields": {"受理号": "X"}}}
    driver = SimpleNamespace(dup_rows=0, dup_ids=[])

    def reader(source, cycle, cursor=None):
        request = SimpleNamespace(cycle_started_at=cycle, query=URL, continuation=cursor and SimpleNamespace(cursor=cursor))
        return SimpleNamespace(request=request, driver=driver, profile=SITE_PROFILES[source], site=source,
                               dup_in_cycle=site_crawler._Reader.dup_in_cycle, note_dup=site_crawler._Reader.note_dup)

    for source, cycle in (("cde_xxgk", None), ("nmpa", CYCLE), ("fda_api_enforcement", CYCLE)):  # 手动读一段、别的读法：不查
        owner = reader(source, cycle)
        assert owner.dup_in_cycle(owner, parsed) is False
    assert asked == []
    owner = reader("cde_xxgk", CYCLE, "c1")
    owner.note_dup = lambda ident: site_crawler._Reader.note_dup(owner, ident)
    assert owner.dup_in_cycle(owner, parsed) is True and asked == [("cde_xxgk", "u1", {"受理号": "X"}, URL, CYCLE, "c1")]
    assert (driver.dup_rows, driver.dup_ids) == (1, ["X"])


def test_dup_across_segments_the_cycle_start_goes_into_the_request_and_not_into_the_watch_key():
    from fetch import catalog, source_refresh

    given = next(w for w in catalog.WATCHES if w["id"] == "cde-xxgk-1-2018")
    watch = source_refresh.SourceWatch.model_validate(given)
    stamped = {**given, "request": {**given["request"], "cycle_started_at": CYCLE.isoformat()}}
    same = source_refresh.SourceWatch.model_validate(stamped)
    assert source_refresh._key(watch) == source_refresh._key(same)  # 请求里多一个周期时间，不让每个计划变成新的 watch
    assert FetchRequest.model_validate(stamped["request"]).cycle_started_at == CYCLE
