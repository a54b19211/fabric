"""M39-R9：列表上的每个条目都要有去处。存了；跳过（别站链接、不采的子栏、同一篇第二次出现，逐条记网址和原因）；读不到（本站但链接样式
不认识、条目里找不到链接，逐条记网址和原因，占容差，不许算跳过）。三种都算进 rows_listed。不联网：浏览器页面、详情页读取都换成替身。"""

import json
from types import SimpleNamespace

from test_site_crawler import fake_web, pages_of  # noqa: F401  同一套详情页替身

from fetch import site_crawler
from fetch.pagination import BasePaginationDriver, JsClickDriver, UrlPatternDriver
from fetch.site_crawler import read_site
from fetch.site_profiles import SITE_PROFILES
from store.record_models import EntrySkipped, FetchContinuation, FetchRequest, ItemUnreadable

POLICY = "https://www.cde.org.cn/main/policy/listpage/9f9c74c73e0f8f56a8bfbc646055026d"
OWN = "https://www.cde.org.cn/main/policy/view/aaa"
OTHER_SITE = "https://www.nmpa.gov.cn/xxgk/fgwj/flxzhfg/20260127172639127.html"
UNKNOWN = "https://www.cde.org.cn/main/somethingnew/view/bbb"


def test_external_skipped_a_page_of_three_entries_is_one_stored_one_skipped_one_unread_and_rows_listed_is_3(fake_web, monkeypatch):
    """一页三个条目：本站认得的、别站的、本站但链接样式不认识的：存 1、跳过 1、读不到 1，rows_listed 是 3。"""
    class Driver:
        total = 3

        def iter_detail_urls(self):
            yield from [OWN, OTHER_SITE, ItemUnreadable(UNKNOWN, "unknown_link_style")]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    got = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100))
    assert pages_of(got) == [OWN]
    assert got["skipped_items"] == [{"url": OTHER_SITE, "reason": "off_site_link"}]
    assert got["unread_items"] == [{"url": UNKNOWN, "reason": "unknown_link_style"}]
    assert got["rows_listed"] == 3 and got["source_total"] == 3
    assert got["stop_reason"] == "items_unread" and got["upstream_pagination_exhausted"] is False and got["bottom_reached"] is True


def test_external_skipped_an_entry_the_driver_marks_as_a_second_appearance_is_skipped_with_its_reason(fake_web, monkeypatch):
    class Driver:
        def iter_detail_urls(self):
            yield from [OWN, EntrySkipped(OWN, "duplicate_article")]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    got = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100))
    assert pages_of(got) == [OWN] and got["rows_listed"] == 2
    assert got["skipped_items"] == [{"url": OWN, "reason": "duplicate_article"}] and got["unread_items"] == []


def test_external_skipped_the_read_goes_on_from_a_skipped_or_unread_entry_by_its_place_in_the_list(fake_web, monkeypatch):
    """续读：额度用完停在某一条上，下一段接着读；跳过和读不到的条目也占位置，前面的不重记。"""
    second = "https://www.cde.org.cn/main/policy/view/ccc"

    class Driver:
        def iter_detail_urls(self):
            yield from [OTHER_SITE, ItemUnreadable(UNKNOWN, "unknown_link_style"), OWN, second]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    one = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=3))  # 第 1 个详情页 + 它的 2 个附件
    assert pages_of(one) == [OWN] and one["next_continuation"] is not None
    assert one["rows_listed"] == 3 and len(one["skipped_items"]) == 1 and len(one["unread_items"]) == 1
    rest = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100, continuation=one["next_continuation"]))
    assert pages_of(rest) == [second] and rest["skipped_items"] == [] and rest["unread_items"] == []


class PW:
    """浏览器页面替身：evaluate 回一页上每个条目里的链接（m：匹配 list_item_selector 的，l：所有的）。"""

    def __init__(self, found):
        self.found, self.asked = found, []

    def evaluate(self, script, arg):
        self.asked.append(arg)
        return self.found


def click_driver(site="cde"):
    return JsClickDriver(site, SITE_PROFILES[site], POLICY)


def test_external_skipped_click_list_every_entry_gets_one_of_the_three_destinations():
    found = [{"m": ["/main/policy/view/aaa", "/main/policy/view/aaa"], "l": ["/main/policy/view/aaa", "/main/policy/view/aaa"]},
             {"m": [], "l": [OTHER_SITE, OTHER_SITE]},  # 别站
             {"m": [], "l": ["/main/somethingnew/view/bbb"]},  # 本站、链接样式不认识
             {"m": [], "l": []},  # 没有链接
             {"m": [], "l": ["#", "javascript:void(0)"]},  # 只有没去处的链接：也算没有链接
             {"m": ["/main/policy/view/aaa"], "l": ["/main/policy/view/aaa"]}]  # 同一页上第二次出现
    items = click_driver()._page_entries(PW(found), SITE_PROFILES["cde"]["list_item_selector"], 2)
    assert len(items) == 6  # 条目有几个，交出几项：和站上数的条数对得上
    assert items[0] == OWN and items[1] == OTHER_SITE and items[5] == EntrySkipped(OWN, "duplicate_article")
    assert isinstance(items[2], ItemUnreadable) and (items[2].url, items[2].reason) == (UNKNOWN, "unknown_link_style")
    assert [(i.url, i.reason) for i in items[3:5]] == [(POLICY + "#第3页第4条", "no_link"), (POLICY + "#第3页第5条", "no_link")]


def test_external_skipped_zdyz_rows_are_entries_too_and_a_site_without_an_entry_selector_keeps_the_old_way():
    zdyz = click_driver("cde_zdyz")
    assert zdyz._page_entries(PW([{"m": [], "l": []}]), SITE_PROFILES["cde_zdyz"]["list_item_selector"], 0)[0].reason == "no_link"
    assert SITE_PROFILES["cde"]["entry_selector"] == "div.news_item"
    assert SITE_PROFILES["cde_zdyz"]["entry_selector"] == ".layui-table-body tbody tr"
    other = JsClickDriver("nmpa", SITE_PROFILES["nmpa"], POLICY)  # 没配 entry_selector：不动
    other.site_cfg = {"list_item_selector": "a"}
    pw = PW([])
    assert other._page_entries(pw, "a", 0) is None and pw.asked == []
    assert click_driver("cde")._page_entries(PW([]), "a", 0) is None  # 页面上一个条目元素都没有：照老办法


def test_hymlj_rows_are_entries_and_the_fill_pass_accepts_the_site():
    from ops.recollect import fill_supported

    hymlj = click_driver("cde_hymlj")
    assert hymlj._page_entries(PW([{"m": [], "l": []}]), SITE_PROFILES["cde_hymlj"]["list_item_selector"], 0)[0].reason == "no_link"
    assert SITE_PROFILES["cde_hymlj"]["entry_selector"] == ".layui-table-body tbody tr"
    assert fill_supported({"request": {"source_id": "cde_hymlj"}})


class Row:
    def __init__(self, hrefs, text=""):
        self.hrefs, self.text = hrefs, text

    def css(self, selector):
        return [SimpleNamespace(attrib={"href": href}) for href in self.hrefs]

    def get_all_text(self, strip=True):
        return self.text


def test_external_skipped_url_pattern_rows_a_row_without_a_link_is_unread_and_a_repeat_on_the_page_is_skipped():
    driver = UrlPatternDriver("nmpa", SITE_PROFILES["nmpa"], "https://www.nmpa.gov.cn/yaopin/ypggtg/index.html")
    driver.page = 3
    page = SimpleNamespace(css=lambda selector: [
        Row(["/xxgk/ggtg/ypggtg/a/20260101000000111.html"], "公告 2026-01-01"), Row([], "没有链接 2026-01-02"),
        Row(["https://www.cde.org.cn/x"], "别站 2026-01-03"), Row(["/xxgk/ggtg/ypggtg/a/20260101000000111.html"], "重复 2026-01-04")])
    rows = driver._dated_rows(page)
    assert [type(url).__name__ for url, _ in rows] == ["str", "ItemUnreadable", "str", "EntrySkipped"]
    assert rows[0][0] == "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/a/20260101000000111.html" and rows[0][1] == "2026-01-01"
    assert (rows[1][0].url, rows[1][0].reason) == ("https://www.nmpa.gov.cn/yaopin/ypggtg/index.html#第4页第2条", "no_link")
    assert rows[2][0] == "https://www.cde.org.cn/x"  # 别站的交给读取方记 off_site_link 跳过
    assert rows[3][0] == EntrySkipped(rows[0][0], "duplicate_article")


def test_external_skipped_url_pattern_list_pages_count_every_row_as_the_first_page_rows(monkeypatch):
    """第 1 页行数（闸门核 page_size）数的是列表上的行，没有链接的行也算一行。"""
    driver = UrlPatternDriver("nmpa", SITE_PROFILES["nmpa"], "https://www.nmpa.gov.cn/yaopin/ypggtg/index.html")
    page = SimpleNamespace(css=lambda selector: [Row(["/a"], "2026-01-01"), Row([], "2026-01-02")])
    monkeypatch.setattr(driver, "_iter_list_pages", lambda: iter([page]))
    assert len(list(driver.iter_detail_urls())) == 2 and driver.first_page_rows == 2


def test_external_skipped_the_base_class_is_the_one_that_walks_the_rows():
    assert UrlPatternDriver._dated_rows is BasePaginationDriver._dated_rows


def test_external_skipped_the_same_url_listed_twice_on_a_site_without_article_numbers_is_skipped_the_second_time(fake_web, monkeypatch):
    """站上把同一篇列了两遍（cde 的政策法规在第 2、3 页交界处）：第二次出现记跳过（duplicate_article），不再读一遍，三个条目都算进 rows_listed。"""
    class Driver:
        def iter_detail_urls(self):
            yield from [OWN, OWN, OTHER_SITE]

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    got = read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100))
    assert pages_of(got) == [OWN] and got["rows_listed"] == 3
    assert got["skipped_items"] == [{"url": OWN, "reason": "duplicate_article"}, {"url": OTHER_SITE, "reason": "off_site_link"}]


# ---- 同一个网址再出现：同一页里是站上真列了两遍，跨页是翻页重叠（M39-R9 改、R12；pager_overlap） ---------------------------------------


class Paged:
    """翻页驱动替身：每页交一批条目，交之前把 page（从 0 数）记成这一页。"""

    total = 3

    def __init__(self, *pages):
        self.pages, self.page = pages, None

    def iter_detail_urls(self):
        for number, urls in enumerate(self.pages):
            self.page = number
            yield from urls


def read_paged(monkeypatch, *pages, **kwargs):
    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Paged(*pages))
    return read_site(FetchRequest(source_id="cde", query=POLICY, max_records=100, **kwargs))


def test_pager_overlap_a_repeat_on_the_same_page_is_duplicate_article_and_not_an_overlap(fake_web, monkeypatch):
    got = read_paged(monkeypatch, [OWN, OWN, OTHER_SITE])
    assert pages_of(got) == [OWN] and got["rows_listed"] == 3
    assert got["skipped_items"] == [{"url": OWN, "reason": "duplicate_article"}, {"url": OTHER_SITE, "reason": "off_site_link"}]
    assert got["pager_overlaps"] == []


def test_pager_overlap_a_repeat_on_another_page_is_an_overlap_not_a_skip_and_is_not_read_twice(fake_web, monkeypatch):
    """跨页再出现：不是重复文章，是翻页重叠。不读第二遍，不算跳过（不拿来平账），记进 pager_overlaps（网址、这一次在第几页、上一次在第几页），
    照样算进 rows_listed。"""
    second = "https://www.cde.org.cn/main/policy/view/ccc"
    got = read_paged(monkeypatch, [OWN], [OWN, second])
    assert pages_of(got) == [OWN, second] and got["rows_listed"] == 3
    assert got["skipped_items"] == [] and got["unread_items"] == []
    assert got["pager_overlaps"] == [{"url": OWN, "page": 2, "first_page": 1}]


def test_pager_overlap_an_off_site_entry_on_two_pages_is_skipped_once_and_the_second_is_an_overlap(fake_web, monkeypatch):
    got = read_paged(monkeypatch, [OTHER_SITE], [OTHER_SITE, OWN])
    assert got["skipped_items"] == [{"url": OTHER_SITE, "reason": "off_site_link"}]  # 不许记两次跳过
    assert got["pager_overlaps"] == [{"url": OTHER_SITE, "page": 2, "first_page": 1}] and got["rows_listed"] == 3
    assert pages_of(got) == [OWN]


class Resumable(Paged):
    """能直接取记下的那一页的翻页驱动替身（resume_at）：续读不从第 1 页重放。"""

    start = 0

    def resume_at(self, page, pu=None):
        self.start = page
        return True

    def iter_detail_urls(self):
        for number in range(self.start, len(self.pages)):
            self.page = number
            yield from self.pages[number]


def resume_paged(monkeypatch, pages, **position):
    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Resumable(*pages))
    cursor = json.dumps({"a": 0, "p": 0, **position})
    request = FetchRequest(source_id="cde", query=POLICY, max_records=100,
                           continuation=FetchContinuation(cursor=cursor, read_count=position["i"]))
    return read_site(request)


def test_pager_overlap_after_a_resume_the_anchor_url_again_is_judged_by_the_page_it_was_last_on(fake_web, monkeypatch):
    """续读后再碰到上一段最后读到的那一条的网址：它上一次在上一页的，是跨页（pager_overlap）；在同一页的，是同页（duplicate_article）。"""
    first, last = "https://www.cde.org.cn/main/policy/view/first", "https://www.cde.org.cn/main/policy/view/last"
    got = resume_paged(monkeypatch, [[first, OWN], [OWN, last]], i=2, page=0, row=2, anchor=OWN)  # 锚在第 1 页，下一页开头又是它
    assert got["pager_overlaps"] == [{"url": OWN, "page": 2, "first_page": 1}] and got["skipped_items"] == []
    assert pages_of(got) == [last]
    got = resume_paged(monkeypatch, [[first], [OWN, OWN, last]], i=2, page=1, row=1, anchor=OWN)  # 锚在第 2 页，紧接着同一页又列了一遍
    assert got["skipped_items"] == [{"url": OWN, "reason": "duplicate_article"}] and got["pager_overlaps"] == []
    assert pages_of(got) == [last]
