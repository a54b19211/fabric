"""M39-R7：站上重复的行按整个周期算。一对重复行被续读切在两段里，第二段认得出、记 1 行，对账仍然是平的；上一周期存的旧版本在新周期
读到不算重复；续读自己造成的重读（续读那一页的前半页）、读取方没读到的行都不记。不连库、不联网：浏览器、库里的查询都换成替身。"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from fetch import coverage, json_list, site_crawler
from fetch.json_list import JsonListDriver
from fetch.site_crawler import read_site
from fetch.site_profiles import SITE_PROFILES
from store.record_models import DupRow, FetchContinuation, FetchRequest, ReRead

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
    """JsonListDriver，浏览器换成替身：从续读位置所在的页起，一页一页交；前面的页只给占位（和真的 _crawl 一样）。
    返回 box：box["now"] 是站上现在的列表（可以在两段之间换掉，模拟列表在读的中途动了）。"""
    monkeypatch.setattr(json_list, "PAGE_SIZE", str(size))
    box = {"now": listing}

    def make(site, profile, query):
        driver = JsonListDriver(site, profile, query)

        def crawl(emit, resume_at):
            now = box["now"]
            skip = resume_at // size
            driver._begin(now[skip])  # 真的 _crawl 在取到这一段第一页的列表数据以后做的
            if skip and not emit([None] * (skip * size)):
                return
            later = iter(now[skip + 1:])
            driver._read_pages(emit, now[skip], skip + 1, lambda: next(later))

        driver._crawl = crawl
        return driver

    monkeypatch.setattr(site_crawler, "make_driver", make)
    return box


def run(monkeypatch, records, box=None, change=None):
    """读一个周期，每段最多读 records 条，一段一段读到底。库里的查询换成替身：只认这个周期前面几段读到的记录号（每段读完记进去）；
    上一周期存在库里的不在其中，不算。change(第几段, box)（box 是 fake_driver 返回的）：每段读之前调，可以换掉站上的列表。返回各段的读取结果。"""
    seen = set()
    monkeypatch.setattr(site_crawler, "_earlier_in_cycle", lambda site, rid, fields, query, since, cursor: rid in seen)
    request = FetchRequest(source_id="cde_xxgk", query=URL, max_records=records, deadline_seconds=60, cycle_started_at=CYCLE)
    legs = []
    while True:
        if change:
            change(len(legs), box)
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


# ---- 列表在读的中途动了：重读的行不算重复行（M39-R7 补，list_moved） -----------------------------------------------------


def moving(size, *snapshots):
    """列表在读的中途动了：第 i 页取自第 i 份快照（取这一页那一刻站上的列表），总数是那一刻的行数。"""
    return [pages(size, *numbers)[i] for i, numbers in enumerate(snapshots)]


def leg_sums(legs):
    return (sum(leg["reread_rows"] for leg in legs), sum(leg["dup_rows"] for leg in legs))


def test_list_moved_between_two_segments_total_up_by_2_without_a_real_dup_is_2_rereads(monkeypatch):
    """(1) 站上 6 行，每段读 3 条；两段之间前面多了 2 行（总数 6 → 8），第二段取页，续读位置后面的 2 行是刚读过的第 2、3 行：
    reread_rows 2、dup_rows 0；新的 2 行在前面，这个周期读不到（gap 是 k）。"""
    box = fake_driver(monkeypatch, pages(3, 1, 2, 3, 4, 5, 6), 3)
    legs = run(monkeypatch, 3, box, change=lambda n, b: n == 1 and b.update(now=pages(3, 91, 92, 1, 2, 3, 4, 5, 6)))
    assert leg_sums(legs) == (2, 0) and [leg["reread_rows"] for leg in legs] == [0, 2], legs
    assert len(stored_ids(legs)) == 6 and len(legs) == 2  # 第 1、2、3 行，和第二段的第 4、5、6 行；91、92 读不到
    plate = {"tier": "must", "total_from": "site", "tolerance": 0}
    state = {"state": "idle", "source_total": 8, "bottom_reached_at": "2026-11-27T09:00:00+00:00"}
    line = coverage.build_row("cde-xxgk-1", plate, state, len(stored_ids(legs)), {"dup_rows": 0, "skipped": 0, "unread": 0})
    assert line["gap"] == 2 and line["verdict"] == "short"  # 如实判 short：新加的 2 行这个周期没读到，下一次从头读补上


def test_list_moved_inside_one_segment_total_up_by_1_between_two_fetches_is_1_reread(monkeypatch):
    """(2) 一段之内：第 1 页取页时总数 6，第 2 页取页时前面多了 1 行（总数 7），第 2 页开头的第 3 行是刚读过的：
    reread_rows 1、dup_rows 0。（47c022d 的代码在这里记 dup_rows 1。）"""
    s0, s1 = (1, 2, 3, 4, 5, 6), (90, 1, 2, 3, 4, 5, 6)
    fake_driver(monkeypatch, moving(3, s0, s1, s1), 3)
    legs = run(monkeypatch, records=50)
    assert len(legs) == 1 and legs[0]["reread_rows"] == 1 and legs[0]["dup_rows"] == 0 and legs[0]["dup_ids"] == []
    assert len(stored_ids(legs)) == 6


def test_list_moved_total_up_by_2_then_a_real_dup_pair_cut_into_two_segments_is_2_rereads_and_1_dup(monkeypatch):
    """(3) 两段之间总数多 2，后面还有一对真重复被切在两段里：站上 [1,2,3,4,2',5]（2' 是 2 的重复），第一段读 1、2、3；
    前面多了 2 行以后，第二段开头是 2、3（移动重读 2 行）、4（没读过，块断了）、2'（真重复，记 1 行）：reread_rows 2、dup_rows 1。"""
    box = fake_driver(monkeypatch, pages(3, 1, 2, 3, 4, 2, 5), 3)
    legs = run(monkeypatch, 3, box, change=lambda n, b: n == 1 and b.update(now=pages(3, 91, 92, 1, 2, 3, 4, 2, 5)))
    assert leg_sums(legs) == (2, 1), legs
    assert [id_ for leg in legs for id_ in leg["dup_ids"]] == ["CXSS2600002"]
    assert len(stored_ids(legs)) == 5  # 1、2、3、4、5；91、92 读不到


def test_list_moved_unchanged_total_with_a_real_dup_pair_cut_into_two_segments_is_1_dup_and_no_reread(monkeypatch):
    """(4) 总数没变，一对真重复被切在两段里：dup_rows 1、reread_rows 0（和以前一样）。"""
    box = fake_driver(monkeypatch, pages(2, 1, 2, 3, 1, 4, 5), 2)
    legs = run(monkeypatch, 2, box, change=lambda n, b: None)
    assert leg_sums(legs) == (0, 1) and all("reread_rows" in leg for leg in legs)
    assert len(stored_ids(legs)) == 5


def test_list_moved_total_down_or_unchanged_inside_a_segment_keeps_the_old_rule(monkeypatch):
    """总数变少、或没变的，全部照原来的判法：第 2 页开头的行和已读过的各栏相同，是站上真的重复。"""
    s0, s1 = (1, 2, 3, 3, 4, 5), (1, 2, 3, 3, 4)  # 第 2 页取页时站上少了 1 行
    fake_driver(monkeypatch, moving(3, s0, s1), 3)
    legs = run(monkeypatch, records=50)
    assert leg_sums(legs) == (0, 1)


def test_list_moved_the_block_stops_at_the_first_row_that_was_not_read(monkeypatch):
    """碰到第一条没读过的行，就不再算移动重读：总数多 2（插进来 91 和 1 的孪生行），第 2 页开头是 91（没读过，块断了），后面的孪生行
    各栏和读过的相同，照原来的判法记重复。"""
    s0, s1 = (1, 2, 3, 4, 5), (1, 2, 91, 1, 3, 4, 5)
    fake_driver(monkeypatch, moving(2, s0, s1, s1, s1), 2)
    legs = run(monkeypatch, records=50)
    assert leg_sums(legs) == (0, 1) and len(stored_ids(legs)) == 6


def test_list_moved_a_block_longer_than_a_page_goes_on_with_the_next_page(monkeypatch):
    """一页不够 k 行的接着算下一页：总数多 3，第 3 页的 [2, 3] 和第 4 页的 [4] 都是读过的，共 3 行移动重读，第 4 页的 5 是新的。"""
    s0, s1 = (1, 2, 3, 4, 5, 6, 7, 8), (91, 92, 93, 1, 2, 3, 4, 5, 6, 7, 8)
    fake_driver(monkeypatch, moving(2, s0, s0, s1, s1, s1, s1), 2)
    legs = run(monkeypatch, records=50)
    assert leg_sums(legs) == (3, 0) and len(stored_ids(legs)) == 8


def test_list_moved_a_block_cut_by_the_segment_budget_goes_on_in_the_next_segment(monkeypatch):
    """跨段：第二段开头的 3 行是刚读过的，第一段不会用到名额；跨段的名额（mv）记在续读位置里，没用完的下一段接着算。"""
    box = fake_driver(monkeypatch, pages(4, 1, 2, 3, 4, 5, 6, 7, 8), 4)
    legs = run(monkeypatch, 4, box, change=lambda n, b: n == 1 and b.update(now=pages(4, 91, 92, 93, 1, 2, 3, 4, 5, 6, 7, 8)))
    # 第一段读 1–4；总数 8 → 11；第二段从第 5 个位置读起，位置 4、5、6 是第 2、3、4 行（读过的）：3 行移动重读
    assert [leg["reread_rows"] for leg in legs][:2] == [0, 3] and leg_sums(legs)[1] == 0


def test_list_moved_the_cursor_carries_the_total_and_the_unused_allowance():
    request = FetchRequest(source_id="cde_xxgk", query=URL, continuation=FetchContinuation(
        cursor=json.dumps({"i": 4, "a": 0, "p": 0, "tot": 8, "mv": 2}), read_count=4))
    assert site_crawler._cursor_moved(request) == (8, 2)
    old = FetchRequest(source_id="cde_xxgk", query=URL, continuation=FetchContinuation(
        cursor=json.dumps({"i": 4, "a": 0, "p": 0}), read_count=4))
    assert site_crawler._cursor_moved(old) == (None, 0) and site_crawler._cursor_moved(FetchRequest(source_id="cde_xxgk", query=URL)) == (None, 0)


def test_list_moved_without_a_cycle_start_the_driver_still_knows_but_the_database_is_not_asked(monkeypatch):
    """ops/read_leg.py 读一段没有周期开始的时间：一段之内的移动重读照认，跨段的不查库、不认。"""
    s0, s1 = (1, 2, 3, 4, 5, 6), (90, 1, 2, 3, 4, 5, 6)
    fake_driver(monkeypatch, moving(3, s0, s1, s1), 3)
    monkeypatch.setattr(site_crawler, "_earlier_in_cycle", lambda *a: (_ for _ in ()).throw(AssertionError("不该查库")))
    got = read_site(FetchRequest(source_id="cde_xxgk", query=URL, max_records=50, deadline_seconds=60))
    assert got["reread_rows"] == 1 and got["dup_rows"] == 0


def test_list_moved_driver_marks_the_reread_rows_and_counts_nothing_itself():
    driver = JsonListDriver("cde_xxgk", SITE_PROFILES["cde_xxgk"], URL)
    driver._begin({"total": 6})
    assert driver._record(row(1)) is not None and driver._record(row(2)) is not None
    driver._note_total({"total": 8})  # 又取了一页，总数多了 2
    assert driver._record(row(2)) == ReRead("CXSS2600002", 1)
    assert driver._record(row(9)) is not None  # 没读过的行：块断了
    assert driver._record(row(1)) == DupRow("CXSS2600001")  # 之后各栏相同的重读照重复算
    assert driver.reread_rows == 0 and driver.dup_rows == 0  # 计数是读取方读到这一行时记的
