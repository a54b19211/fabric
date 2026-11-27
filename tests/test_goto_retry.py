"""M39-R13：浏览器打开页面（列表页、详情页）超时或连不上，等 5 秒在同一段里再打开一次，每个页面只多这一次。回 412、403 这类带状态码的回应、
解析错、页面里的操作不重试。超时的那一次照旧记进 http_status 的 error。浏览器用替身，不出网，不真等 5 秒。"""

from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from fetch import pagination, transport, web_client

URL = "https://www.cde.org.cn/main/xxgk/listpage/x"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(transport, "OPEN_RETRY_SECONDS", 0)
    transport.reset_sent()


def page(status=200):
    return SimpleNamespace(status=status, html_content="<html></html>")


def stub_fetch(monkeypatch, answers):
    """StealthyFetcher.fetch 替身：按顺序给结果；异常就抛。返回被叫了几次。"""
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(web_client.StealthyFetcher, "fetch", staticmethod(fetch))
    return calls


def test_goto_retry_first_open_times_out_second_succeeds_so_the_read_goes_on_and_one_error_is_recorded(monkeypatch):
    calls = stub_fetch(monkeypatch, [PlaywrightTimeout("Page.goto: Timeout 30000ms exceeded."), page()])
    got = web_client.fetch_page(URL)
    assert got["page"].status == 200 and len(calls) == 2
    assert transport.SENT["status"] == {"error": 1, "200": 1}  # 超时那一次照旧记在 error 里
    assert transport.SENT["requests"] == 2  # 再打开也是一个请求


def test_goto_retry_a_connection_failure_is_retried_once_too(monkeypatch):
    calls = stub_fetch(monkeypatch, [PlaywrightError("Page.goto: net::ERR_CONNECTION_RESET at " + URL), page()])
    assert web_client.fetch_page(URL)["page"].status == 200 and len(calls) == 2


def test_goto_retry_two_timeouts_in_a_row_fail_as_before_with_two_errors_and_no_third_try(monkeypatch):
    calls = stub_fetch(monkeypatch, [PlaywrightTimeout("Page.goto: Timeout 30000ms exceeded."),
                                     PlaywrightTimeout("Page.goto: Timeout 30000ms exceeded."), page()])
    with pytest.raises(PlaywrightTimeout):
        web_client.fetch_page(URL)
    assert len(calls) == 2 and transport.SENT["status"] == {"error": 2}


@pytest.mark.parametrize("code", [412, 403])
def test_goto_retry_a_response_with_a_status_code_is_the_sites_answer_and_is_not_retried(monkeypatch, code):
    calls = stub_fetch(monkeypatch, [page(code), page()])
    with pytest.raises(RuntimeError, match=f"HTTP {code}"):
        web_client.fetch_page(URL)
    assert len(calls) == 1 and transport.SENT["status"] == {str(code): 1}


def test_goto_retry_a_parse_or_selector_error_is_not_retried(monkeypatch):
    calls = stub_fetch(monkeypatch, [ValueError("选择器找不到"), page()])
    with pytest.raises(ValueError):
        web_client.fetch_page(URL)
    assert len(calls) == 1 and transport.SENT["status"] == {"error": 1}


def test_goto_retry_the_list_page_open_is_retried_once_and_an_http_error_page_is_not(monkeypatch):
    opened = []

    def goto(url, **kwargs):
        opened.append(url)
        if len(opened) == 1:
            raise PlaywrightTimeout("Page.goto: Timeout 30000ms exceeded.")
        return SimpleNamespace(status=200)

    pagination.open_list_page(SimpleNamespace(goto=goto), URL)
    assert len(opened) == 2 and transport.SENT["status"] == {"error": 1, "200": 1} and transport.SENT["list_requests"] == 1
    transport.reset_sent()
    refused = []
    with pytest.raises(PlaywrightError):
        pagination.open_list_page(SimpleNamespace(goto=lambda url, **kw: refused.append(url) or (_ for _ in ()).throw(
            PlaywrightError("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at " + URL))), URL)
    assert len(refused) == 1  # 带状态码的失败不重试


def test_goto_retry_the_direct_request_path_is_left_alone(monkeypatch):
    """直接发请求的一路（use_simple_fetch）不走这里：scrapling 自己按 SIMPLE_FETCH_TRIES 重试，这一轮不改。"""
    seen = {}

    def get(url, **kwargs):
        seen.update(kwargs)
        return page()

    monkeypatch.setattr(web_client.Fetcher, "get", staticmethod(get))
    web_client.fetch_page(URL, use_simple_fetch=True)
    assert seen["retries"] == web_client.SIMPLE_FETCH_TRIES and transport.SENT["status"] == {"200": 1}
