"""点击翻页以后怎么确认翻成了（fetch/pagination.py · JsClickDriver._wait_new_list）：比整页的链接，不只比第一条。不联网。"""

import pytest

from fetch.pagination import JsClickDriver


class Link:
    def __init__(self, href):
        self.href = href

    def get_attribute(self, name):
        return self.href if name == "href" else None


class Page:
    def __init__(self, hrefs, changes=True):
        self.hrefs, self.calls, self.waited, self.changes = hrefs, [], [], changes

    def query_selector_all(self, selector):
        return [Link(h) for h in self.hrefs]

    def wait_for_timeout(self, ms):
        self.waited.append(ms)

    def wait_for_function(self, expression, arg=None, timeout=None):
        self.calls.append((expression, arg, timeout))
        if not self.changes:
            raise TimeoutError("never changed")


def test_the_whole_page_of_links_is_the_signature_and_goes_to_the_browser_as_an_argument():
    page = Page(["/a", "/b", "/c"])
    old = JsClickDriver._links_of(page, "tbody a")
    assert old.split("\n") == ["/a", "/b", "/c"]
    JsClickDriver._wait_new_list(page, "tbody a[href*='detailPage']", old)
    expression, arg, timeout = page.calls[0]
    assert arg == ["tbody a[href*='detailPage']", old] and timeout == 10000  # 选择器带单引号也不用转义
    assert "join(" in expression and "els[0]" not in expression  # 比整页，不只比第一条


def test_an_empty_page_before_the_turn_just_waits_and_a_page_that_never_changes_stops_the_read():
    page = Page([])
    JsClickDriver._wait_new_list(page, "tbody a", "")
    assert page.waited == [3000] and not page.calls
    with pytest.raises(RuntimeError, match="JS翻页未确认新列表"):
        JsClickDriver._wait_new_list(Page(["/a"], changes=False), "tbody a", "/a")
