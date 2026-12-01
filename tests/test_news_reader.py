import json
from types import SimpleNamespace

import pytest

from fetch import news_reader as nr

LIST_HTML = """<html><body><nav><a href="/">首页</a><a href="#top">顶部</a></nav><ul>
<li><a href="/n/1.html">恒瑞医药新药获批上市</a><span>2026-11-20</span></li>
<li><a href="/n/2.html">第二条新闻标题</a><span>2026-11-18</span></li>
<li><a href="/n/1.html">恒瑞医药新药获批上市</a></li>
<li><a href="mailto:a@b.c">联系</a></li></ul><a href="/page/2">下一页</a></body></html>"""


def test_candidates_drop_anchor_mail_duplicates_and_keep_context():
    got = nr.candidates(LIST_HTML, "https://x.com/list/")
    urls = [c["url"] for c in got]
    assert urls == ["https://x.com/", "https://x.com/n/1.html", "https://x.com/n/2.html", "https://x.com/page/2"]
    assert "2026-11-20" in got[1]["context"] and [c["i"] for c in got] == [0, 1, 2, 3]


def test_parse_items_filters_bad_rows():
    reply = '说明 [{"i":1,"title":"A","date":"2026-11-20"},{"i":9,"title":"B"},{"i":2,"title":"","date":null},{"i":3,"title":"C","date":"昨天"}] 完'
    assert nr.parse_items(reply, {1, 2, 3}) == [{"i": 1, "title": "A", "date": "2026-11-20"}, {"i": 3, "title": "C", "date": None}]
    assert nr.parse_items("没有", {1}) == [] and nr.parse_items("[坏", {1}) == []


def test_recognize_uses_page_urls_not_model_urls_and_batches(monkeypatch):
    monkeypatch.setattr(nr, "BATCH", 2)
    cands = [{"i": i, "text": f"t{i}", "context": "", "url": f"https://x/{i}"} for i in range(5)]
    calls = []

    def post(body):
        calls.append(body)
        ids = [int(x) for x in __import__("re").findall(r"\[(\d+)\] 文字", body["messages"][0]["content"])]
        return {"choices": [{"message": {"content": json.dumps([{"i": ids[0], "title": f"标题{ids[0]}", "date": None, "url": "evil"}])}}]}

    monkeypatch.setenv(nr.MODEL_URL_ENV, "http://m/v1")
    got = nr.recognize(cands, post=post)
    assert len(calls) == 3 and [g["url"] for g in got] == ["https://x/0", "https://x/2", "https://x/4"]


def test_title_and_date_matching():
    art = {"text": "2026年11月20日 恒瑞医药新药获批上市。正文……", "titles": ["恒瑞医药新药获批上市 - 恒瑞"]}
    assert nr.title_matches("恒瑞医药新药获批上市", art)
    assert not nr.title_matches("完全不相干的标题内容", art)
    assert nr.date_matches("2026-11-20", art, "") is True
    assert nr.date_matches("2026-11-21", art, "") is False
    assert nr.date_matches(None, art, "") is None
    assert nr.date_matches("2026-11-05", {"text": "Nov 5, 2026", "titles": []}, "") is True


def test_pacer_waits_per_host():
    now, slept = [0.0], []
    pacer = nr.Pacer(10, sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)), clock=lambda: now[0])
    pacer.wait("https://a.com/1")
    pacer.wait("https://b.com/1")
    now[0] += 4
    pacer.wait("https://a.com/2")
    assert slept == [pytest.approx(6.0)]


def fake_get(status, ctype, text):
    return lambda url: SimpleNamespace(status_code=status, headers={"content-type": ctype}, text=text)


def test_robots():
    nr.ROBOTS.clear()
    pacer = nr.Pacer(0)
    deny = fake_get(200, "text/plain", "User-agent: *\nDisallow: /")
    assert nr.robots_ok("https://x.com/news", pacer, deny) is False
    nr.ROBOTS.clear()
    assert nr.robots_ok("https://x.com/news", pacer, fake_get(404, "text/html", "")) is True
    nr.ROBOTS.clear()
    assert nr.robots_ok("https://x.com/news", pacer, fake_get(200, "text/html", "<html>")) is True  # 没有 robots，回了网页
    assert nr.robots_ok("https://x.com/news", pacer, fake_get(200, "text/plain", "User-agent: *\nDisallow:")) is True
    nr.ROBOTS.clear()
    assert nr.robots_ok("https://x.com/n", pacer, lambda u: (_ for _ in ()).throw(OSError())) is True


def test_read_rss():
    xml = "<rss><channel><item><title>甲</title><link>https://p/1</link><pubDate>Tue, 29 Sep 2026</pubDate></item></channel></rss>"
    assert nr.read_rss(xml) == [{"title": "甲", "url": "https://p/1", "date": "Tue, 29 Sep 2026"}]


ART = "<html><head><title>恒瑞医药新药获批上市</title></head><body><h1>恒瑞医药新药获批上市</h1><p>2026-11-20</p>" + "<p>正文内容很长。</p>" * 40 + "</body></html>"


def run_company(entry, pages, monkeypatch):
    nr.ROBOTS.clear()
    monkeypatch.setenv(nr.MODEL_URL_ENV, "http://m/v1")
    seen = []

    def fetch_page(url, **kw):
        seen.append(url)
        return {"page": SimpleNamespace(html_content=pages[url])}

    def post(body):
        return {"choices": [{"message": {"content": '[{"i":1,"title":"恒瑞医药新药获批上市","date":"2026-11-20"}]'}}]}

    out = nr.read_company(entry, nr.Pacer(0), post=post, fetch_page=fetch_page, robots_get=fake_get(404, "text/html", ""))
    return out, seen


def test_read_company_checks_each_item(monkeypatch):
    entry = {"company": "甲", "url": "https://x.com/list/", "mode": "static", "skip": None}
    out, seen = run_company(entry, {"https://x.com/list/": LIST_HTML, "https://x.com/n/1.html": ART}, monkeypatch)
    assert out["status"] == "read" and out["recognized"] == 1
    assert out["items"][0]["title_ok"] is True and out["items"][0]["date_ok"] is True and seen[-1] == "https://x.com/n/1.html"


def test_skip_and_robots_and_refused_make_no_request(monkeypatch):
    skip = {"company": "甲", "url": "https://x.com/l", "mode": "static", "skip": "robots 禁止"}
    out, seen = run_company(skip, {}, monkeypatch)
    assert out["status"] == "skipped" and seen == []

    entry = {"company": "甲", "url": "https://x.com/l", "mode": "static", "skip": None}
    nr.ROBOTS.clear()
    assert nr.read_company(entry, nr.Pacer(0), robots_get=fake_get(200, "text/plain", "User-agent: *\nDisallow: /"))["reason"] == "robots 禁止"

    def refuse(url, **kw):
        raise RuntimeError("HTTP 403，页面请求被拒绝: " + url)

    nr.ROBOTS.clear()
    out = nr.read_company(entry, nr.Pacer(0), fetch_page=refuse, robots_get=fake_get(404, "text/html", ""))
    assert out["status"] == "refused"


def test_verification_page_stops():
    with pytest.raises(nr.Refused):
        nr.fetch("https://x.com/", "static", nr.Pacer(0), lambda url, **kw: {"page": SimpleNamespace(html_content="<html>请完成滑动验证</html>")})


def test_pages_come_from_the_listed_companies_file(tmp_path):
    from ops import sync_listed
    atlas = {"version": "v1", "orgs": [
        {"name_cn": "甲公司", "name_en": "A", "aliases": ["甲"], "exchange": "SSE", "code": "600001", "category": "药企", "cik": None,
         "hkex_stock_id": None, "cninfo_org_id": None, "subsidiaries": [], "source": "manual",
         "news_page": {"url": "https://a.com/news", "mode": "browser", "body": "title_only", "note": "条款"}},
        {"name_cn": "乙公司", "name_en": "B", "aliases": [], "exchange": "SSE", "code": "600002", "category": "药企", "cik": None,
         "hkex_stock_id": None, "cninfo_org_id": None, "subsidiaries": [], "source": "manual"}]}
    formal, _, report = sync_listed.build(atlas, [], [], None)
    assert report["news"] == 1
    path = tmp_path / "listed.json"
    path.write_text(json.dumps(formal, ensure_ascii=False), encoding="utf-8")
    rows = nr.load_pages(path)
    assert rows == [{"company": "甲", "name_cn": "甲公司", "exchange": "SSE", "code": "600001", "url": "https://a.com/news",
                     "mode": "browser", "body": "title_only", "note": "条款"}]


def test_title_only_company_reads_the_list_but_no_article(monkeypatch):
    entry = {"company": "甲", "url": "https://x.com/list/", "mode": "static", "skip": None, "body": "title_only"}
    out, seen = run_company(entry, {"https://x.com/list/": LIST_HTML}, monkeypatch)
    assert out["status"] == "read" and seen == ["https://x.com/list/"]
    assert out["items"] == [{"i": 1, "title": "恒瑞医药新药获批上市", "date": "2026-11-20", "url": "https://x.com/n/1.html"}]


def test_rss_company_is_read_without_the_model():
    nr.ROBOTS.clear()
    xml = "<rss><channel><item><title>甲</title><link>https://p/1</link><pubDate>2026-11-16</pubDate></item></channel></rss>"
    entry = {"company": "乙", "url": "https://p.com/a.rss", "mode": "rss", "body": "store"}
    got = nr.read_feed(entry, nr.Pacer(0), robots_get=fake_get(404, "text/html", ""), get=fake_get(200, "text/xml", xml))
    assert got["status"] == "read" and got["items"][0]["title"] == "甲"
    nr.ROBOTS.clear()
    assert nr.read_feed(entry, nr.Pacer(0), robots_get=fake_get(404, "text/html", ""), get=fake_get(403, "text/html", ""))["status"] == "refused"



def test_recognize_stops_when_enough(monkeypatch):
    monkeypatch.setattr(nr, "BATCH", 2)
    monkeypatch.setenv(nr.MODEL_URL_ENV, "http://m/v1")
    cands = [{"i": i, "text": f"t{i}", "context": "", "url": f"https://x/{i}"} for i in range(6)]
    calls = []

    def post(body):
        calls.append(1)
        return {"choices": [{"message": {"content": '[{"i":%d,"title":"T","date":null}]' % (2 * len(calls) - 2)}}]}

    assert len(nr.recognize(cands, post=post, want=2)) == 2 and len(calls) == 2


def test_robots_read_once_per_host():
    nr.ROBOTS.clear()
    calls = []

    def get(url):
        calls.append(url)
        return SimpleNamespace(status_code=200, headers={"content-type": "text/plain"}, text="User-agent: *\nDisallow: /private")

    pacer = nr.Pacer(0)
    assert nr.robots_ok("https://y.com/a", pacer, get) and nr.robots_ok("https://y.com/b", pacer, get)
    assert not nr.robots_ok("https://y.com/private/c", pacer, get) and len(calls) == 1
