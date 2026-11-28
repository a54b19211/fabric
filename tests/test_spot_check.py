"""M43-R4：ops/spot_check.py。抽 n 篇回原网页核标题、发布日期、附件个数、正文字数。不联网、不连库：库和打开网页都换成替身。"""

import json
from contextlib import contextmanager

import pytest

from fetch.site_crawler import _Reader
from ops import spot_check

ENTRY = "https://www.nmpa.gov.cn/xxgk/fxjzh/ypfxjch/index.html"
URLS = [f"https://www.nmpa.gov.cn/xxgk/fxjzh/ypfxjch/2019010100000{i:04d}.html" for i in range(8)]


def stored_row(title="标题", day="2019-01-01", attachments=2, length=1000):
    raw = json.dumps({"parsed": {"markdown": "字" * length}}, ensure_ascii=False)
    return (title, day, attachments, raw)


def parsed_page(title="标题", day="2019-01-01", attachments=2, length=1000):
    return {"title": title, "publish_date": day, "markdown": "字" * length,
            "attachment_links": [{"url": f"https://www.nmpa.gov.cn/a{i}.doc", "name": f"附件{i}"} for i in range(attachments)]}


def test_spot_check_the_same_day_picks_the_same_articles_and_another_day_may_not():
    assert spot_check.pick(URLS, 5, "2026-11-28") == spot_check.pick(list(reversed(URLS)), 5, "2026-11-28")
    assert len(set(spot_check.pick(URLS, 5, "2026-11-28"))) == 5 and len(spot_check.pick(URLS[:3], 5, "2026-11-28")) == 3
    assert any(spot_check.pick(URLS, 5, f"2026-12-{d:02d}") != spot_check.pick(URLS, 5, "2026-11-28") for d in range(1, 8))


@pytest.mark.parametrize("stored,fresh,ok", [(1000, 1000, True), (1000, 1020, True), (1000, 980, True), (1000, 1021, False),
                                             (1000, 979, False), (0, 0, True), (0, 1, False)])
def test_spot_check_length_may_differ_by_two_percent_of_the_stored_length(stored, fresh, ok):
    assert spot_check.length_ok(stored, fresh) is ok


@pytest.mark.parametrize("changed,field", [({"title": "别的标题"}, "title"), ({"day": "2019-01-02"}, "date"),
                                           ({"attachments": 3}, "attachments"), ({"length": 1100}, "length")])
def test_spot_check_one_thing_different_makes_that_article_not_ok(changed, field):
    stored = spot_check.stored_view(stored_row())
    line = spot_check.compare(URLS[0], stored, spot_check.fresh_view(parsed_page(**changed)))
    assert line["ok"] is False and line[field] is False
    assert [k for k in ("title", "date", "attachments", "length") if line[k]] == [k for k in ("title", "date", "attachments", "length") if k != field]


def test_spot_check_all_four_the_same_is_ok():
    line = spot_check.compare(URLS[0], spot_check.stored_view(stored_row()), spot_check.fresh_view(parsed_page()))
    assert line["ok"] is True and line["stored"] == line["fresh"] == {"title": "标题", "date": "2019-01-01", "attachments": 2, "length": 1000}


def test_spot_check_blocked_status_is_found_only_for_412_and_403():
    assert spot_check.blocked_status(RuntimeError("HTTP 412，页面请求被拒绝: x")) == "412"
    assert spot_check.blocked_status(RuntimeError("HTTP 403，页面请求被拒绝: x")) == "403"
    assert spot_check.blocked_status(RuntimeError("HTTP 404，页面请求被拒绝: x")) is None


class FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        text = str(sql)
        if "ORDER BY source_record_id" in text:
            return [(u,) for u in self.rows]
        return type("R", (), {"first": lambda self_: stored_row()})()


class FakeEngine:
    def __init__(self, rows):
        self.rows = rows

    @contextmanager
    def begin(self):
        yield FakeConn(self.rows)


@pytest.fixture
def harness(monkeypatch, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    monkeypatch.setattr("ops.read_leg.preflight_bad", lambda site: [])
    monkeypatch.setattr("fetch.site_crawler._fabric_reader", lambda: FakeEngine(URLS))
    opened = []

    def run(open_page, n=5):
        monkeypatch.setattr(_Reader, "open_page", lambda self, url: (opened.append(url), open_page(url))[1])
        code = spot_check.main(["nmpa-fxjzh", "--n", str(n)])
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        return code, lines, opened

    return run


def test_spot_check_four_the_same_on_all_five_gives_five_ok_and_no_write(harness):
    code, lines, opened = harness(lambda url: (None, parsed_page(), []))
    assert code == 0 and len(opened) == 5 and len(set(opened)) == 5
    assert lines[-1]["watch_id"] == "nmpa-fxjzh" and lines[-1]["checked"] == 5 and lines[-1]["ok"] == 5
    assert all(line["ok"] for line in lines[:-1]) and set(lines[0]) >= {"url", "title", "date", "attachments", "length", "ok"}


def test_spot_check_one_article_that_changed_is_not_ok_and_the_exit_code_says_so(harness):
    pages = iter([parsed_page(), parsed_page(attachments=1), parsed_page(), parsed_page(), parsed_page()])
    code, lines, _ = harness(lambda url: (None, next(pages), []))
    assert code == 1 and lines[-1]["checked"] == 5 and lines[-1]["ok"] == 4
    assert [line["ok"] for line in lines[:-1]].count(False) == 1


def test_spot_check_a_412_stops_at_once_and_reports_it(harness):
    def blocked(url):
        raise RuntimeError("HTTP 412，页面请求被拒绝: " + url)

    code, lines, opened = harness(blocked)
    assert code == 4 and len(opened) == 1 and lines[-1]["error"] == "blocked" and lines[-1]["status"] == "412"
    assert lines[-1]["ok"] == 0 and lines[-1]["checked"] == 1


def test_spot_check_a_page_that_will_not_open_is_not_ok_but_the_next_one_is_tried(harness):
    calls = []

    def flaky(url):
        calls.append(url)
        if len(calls) == 2:
            raise RuntimeError("HTTP 404，页面请求被拒绝: " + url)
        return None, parsed_page(), []

    code, lines, opened = harness(flaky)
    assert code == 1 and len(opened) == 5 and lines[-1]["checked"] == 5
    assert any("error" in line and line["ok"] is False for line in lines[:-1])


def test_spot_check_refuses_an_unknown_watch_and_a_wrong_database_name(monkeypatch, capsys):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert spot_check.main(["no-such-watch"]) == 2
    monkeypatch.setenv("FABRIC_DB", "fabric_check")
    monkeypatch.setenv("DATAFABRIC_DATABASE_URL", "postgresql://x@h/fabric")
    assert spot_check.main(["nmpa-fxjzh"]) == 2
    out = capsys.readouterr().out
    assert "unknown_watch" in out and "FABRIC_DB_mismatch" in out
