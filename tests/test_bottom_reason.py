"""M43-R2：回执里的 bottom_reason。按网址规律翻页的列表读到底，记下是哪一种：last_page_404、before_history_from、empty_page、max_pages。
只记原因，不改翻页和停下的判断。不联网：列表页的取页换成替身。"""

from types import SimpleNamespace

import pytest
from test_site_crawler import fake_web, pages_of  # noqa: F401  同一套详情页替身

from fetch import site_crawler
from fetch.pagination import CssNextBtnDriver, UrlPatternDriver
from fetch.site_crawler import read_site
from fetch.site_profiles import SITE_PROFILES
from store import records
from store.record_models import FetchRequest

ENTRY = "https://www.nmpa.gov.cn/yaopin/ypggtg/index.html"
ART = "/xxgk/ggtg/ypggtg/a/2026010100000{:04d}.html"


class Row:
    def __init__(self, href, text):
        self.href, self.text = href, text

    def css(self, selector):
        return [SimpleNamespace(attrib={"href": self.href})]

    def get_all_text(self, strip=True):
        return self.text


def list_page(count, day="2026-01-01", start=0):
    return {"page": SimpleNamespace(css=lambda selector: [Row(ART.format(start + i), f"公告 {day}") for i in range(count)])}


def walk(monkeypatch, pages, max_pages=1000):
    """驱动一页一页取 pages 里的页：字符串 "404" 表示这一页站点回 404，其余是页面替身。返回（驱动，一共取了几页，交出的条目数）。"""
    driver = UrlPatternDriver("nmpa", SITE_PROFILES["nmpa"], ENTRY)
    driver.max_pages = max_pages
    asked = []

    def fetch(url):
        asked.append(url)
        got = pages[len(asked) - 1]
        if got == "404":
            raise RuntimeError("HTTP 404，页面请求被拒绝: " + url)
        return got

    monkeypatch.setattr(driver, "_fetch", fetch)
    return driver, asked, list(driver.iter_detail_urls())


def test_bottom_reason_last_page_404(monkeypatch):
    driver, asked, urls = walk(monkeypatch, [list_page(3), list_page(3, start=10), "404"])
    assert driver.bottom_reason == "last_page_404" and len(asked) == 3 and len(urls) == 6


def test_bottom_reason_before_history_from(monkeypatch):
    """这一页上出现了 2014-01-01 以前的条目：这一页的新条目照交，不再翻下一页。"""
    old = {"page": SimpleNamespace(css=lambda selector: [Row(ART.format(20), "公告 2014-02-01"), Row(ART.format(21), "公告 2013-12-31")])}
    driver, asked, urls = walk(monkeypatch, [list_page(3), old, list_page(3, start=30)])
    assert driver.bottom_reason == "before_history_from" and len(asked) == 2 and len(urls) == 4


def test_bottom_reason_empty_page(monkeypatch):
    """打开的这一页一条都没有（站点对不存在的页码回首页、解析出 0 条，状态码 200）。"""
    driver, asked, urls = walk(monkeypatch, [list_page(3), list_page(0)])
    assert driver.bottom_reason == "empty_page" and len(asked) == 2 and len(urls) == 3


def test_bottom_reason_max_pages(monkeypatch):
    driver, asked, urls = walk(monkeypatch, [list_page(2, start=i * 10) for i in range(3)], max_pages=3)
    assert driver.bottom_reason == "max_pages" and len(asked) == 3 and len(urls) == 6


def test_bottom_reason_a_reader_that_stops_early_leaves_none(monkeypatch):
    """读的人读满了就不再要后面的：驱动没走到头，就没有原因。"""
    driver = UrlPatternDriver("nmpa", SITE_PROFILES["nmpa"], ENTRY)
    monkeypatch.setattr(driver, "_fetch", lambda url: list_page(3))
    urls = driver.iter_detail_urls()
    next(urls)
    urls.close()
    assert driver.bottom_reason is None


def test_bottom_reason_other_paging_ways_have_none():
    assert CssNextBtnDriver.reports_bottom_reason is False and UrlPatternDriver.reports_bottom_reason is True
    driver = CssNextBtnDriver("nmpa", SITE_PROFILES["nmpa"], ENTRY)
    driver._bottom("empty_page")
    assert driver.bottom_reason is None


def test_bottom_reason_receipt_only_when_the_list_reached_the_bottom(fake_web, monkeypatch):
    urls = [f"https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/{i:04d}.html" for i in range(3)]

    class Driver:
        bottom_reason = None

        def iter_detail_urls(self):
            yield from urls
            self.bottom_reason = "last_page_404"

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    done = read_site(FetchRequest(source_id="nmpa", query=ENTRY, max_records=100))
    assert pages_of(done) == urls and done["bottom_reached"] is True and done["bottom_reason"] == "last_page_404"
    cut = read_site(FetchRequest(source_id="nmpa", query=ENTRY, max_records=3))  # 读满停下，列表没翻到底
    assert cut["bottom_reached"] is False and "bottom_reason" not in cut and cut["stop_reason"] == "record_budget"


def test_bottom_reason_a_driver_that_gives_no_reason_leaves_the_receipt_without_it(fake_web, monkeypatch):
    class Driver:
        def iter_detail_urls(self):
            yield "https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/0001.html"

    monkeypatch.setattr(site_crawler, "make_driver", lambda site, profile, url: Driver())
    done = read_site(FetchRequest(source_id="nmpa", query=ENTRY, max_records=100))
    assert done["bottom_reached"] is True and "bottom_reason" not in done


@pytest.mark.parametrize("key", ["bottom_reason"])
def test_bottom_reason_is_on_the_list_of_receipt_keys_that_get_stored(key):
    assert key in records.REPORTED
