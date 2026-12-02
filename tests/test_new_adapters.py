"""2026-11-17 接通的读取函数：预印本、arXiv、SEC filing、通用 RSS。都用罐头响应，不联网。"""
import httpx

from fetch import transport
from fetch.sites import arxiv, biorxiv, rss_press, sec_filings
from store.record_models import GroupStart, ItemUnreadable, make_uuid


def serve(monkeypatch, answers):
    """transport.get 按网址里的关键字给罐头响应；没有对应的回 404。"""
    def get(url, params=None, **_):
        for key, body in answers.items():
            if key in url:
                kind = {"json": body} if isinstance(body, (dict, list)) else {"content": body}
                return httpx.Response(200, request=httpx.Request("GET", url), **kind)
        return httpx.Response(404, request=httpx.Request("GET", url))
    monkeypatch.setattr(transport, "get", get)


def test_openrxiv_gives_the_latest_version_of_each_preprint_newest_first(monkeypatch):
    paper = {"doi": "10.1101/1", "title": "A  title", "abstract": "Text.", "date": "2026-11-16", "version": "1"}
    serve(monkeypatch, {"/details/biorxiv/": {"messages": [{"total": 2}], "collection": [
        paper, {**paper, "version": "2", "abstract": "Revised."}]}})
    out = list(biorxiv.iter_openrxiv({"server": "biorxiv", "days": 1}))
    assert len(out) == 1 and out[0]["uuid"] == make_uuid("biorxiv:10.1101/1")
    assert out[0]["markdown"] == "# A title\n\nRevised." and out[0]["source_url"].endswith("10.1101/1v2")


def test_arxiv_reads_the_atom_feed_and_drops_the_version_from_the_record_key(monkeypatch):
    feed = (b"<feed xmlns='http://www.w3.org/2005/Atom'><entry><id>http://arxiv.org/abs/2611.00001v2</id>"
            b"<title>T</title><summary>S</summary><published>2026-11-16T01:02:03Z</published>"
            b"<category term='q-bio.BM'/></entry></feed>")
    serve(monkeypatch, {"export.arxiv.org": feed})
    out = list(arxiv.iter_arxiv({"search_query": "cat:q-bio.*"}))
    assert [(r["uuid"], r["publish_date"], r["extra"]["version"]) for r in out] == [
        (make_uuid("arxiv:2611.00001"), "2026-11-16", "2")]


def test_sec_filing_text_keeps_section_headings_and_an_oversized_filing_is_unread(monkeypatch):
    html = (b"<html><body><div><p>Item 1. | Business | 5</p></div><p>Item 1. Business</p><p>We make drugs.</p>"
            b"<table><tr><td>Revenue</td><td>10</td></tr></table></body></html>")
    assert sec_filings.html_text(html) == "Item 1. | Business | 5\n\n## Item 1. Business\n\nWe make drugs.\n\nRevenue | 10"
    # text written straight into a block beside other blocks is kept (2026-11-17: 3.6% of a 10-Q was lost)
    mixed = b"<div>Lead in <b>bold</b><p>Para.</p>tail text<table><tr><td><div>cell block</div></td><td>x</td></tr></table></div>"
    assert sec_filings.html_text(mixed) == "Lead in bold\n\nPara.\n\ntail text\n\ncell block\n\nx"
    recent = {"form": ["10-Q", "4", "10-K"], "filingDate": ["2026-11-03", "2026-11-02", "2026-02-20"],
              "reportDate": ["2026-09-27", "", "2025-12-31"], "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3"],
              "primaryDocument": ["q.htm", "x.xml", "k.htm"], "items": ["", "", ""]}
    serve(monkeypatch, {"company_tickers.json": {"0": {"cik_str": 78003, "ticker": "PFE", "title": "PFIZER INC"}},
                        "/submissions/": {"filings": {"recent": recent}}, "q.htm": html,
                        "k.htm": b"<p>" + b"x" * 1100000 + b"</p>"})
    out = list(sec_filings.iter_sec_filings({"site": "sec_filings", "forms": ["10-K", "10-Q"], "tickers": ["PFE"]}))
    assert out[0] == GroupStart(0) and out[1].site_total == 2 and out[2]["title"] == "PFIZER INC 10-Q（2026-09-27）"  # out[1] 是 GroupInfo
    assert out[2]["uuid"] == make_uuid("sec_filings:0001-26-1") and "## Item 1. Business" in out[2]["markdown"]
    assert isinstance(out[3], ItemUnreadable) and "1 MiB" in out[3].reason and out[3].group == "PFE" and len(out) == 4


def test_rss_reads_rss_and_atom_items_newest_first_and_reports_a_feed_it_cannot_read(monkeypatch):
    rss = (b"<rss><channel><item><title>Old</title><link>https://a/1</link><pubDate>Wed, 11 Nov 2026 21:30:00 +0000"
           b"</pubDate><description>&lt;p&gt;Body one.&lt;/p&gt;&lt;p&gt;Two.&lt;/p&gt;</description></item></channel></rss>")
    atom = (b"<feed xmlns='http://www.w3.org/2005/Atom'><entry><title>New</title><link href='https://b/2'/>"
            b"<published>2026-11-13T12:00:00Z</published><summary>Short.</summary></entry></feed>")
    serve(monkeypatch, {"a.example": rss, "b.example": atom})
    feeds = [{"name": n, "url": f"https://{n}.example/feed"} for n in ("a", "b", "c")]
    out = list(rss_press.iter_rss({"site": "rss_press", "feeds": feeds}))
    assert isinstance(out[0], ItemUnreadable) and out[0].url == "https://c.example/feed"
    assert [(r["title"], r["publish_date"], r["markdown"]) for r in out[1:]] == [
        ("New", "2026-11-13", "# New\n\nShort."), ("Old", "2026-11-11", "# Old\n\nBody one.\n\nTwo.")]


def test_openrxiv_leaves_out_the_excluded_categories_and_keeps_the_rest(monkeypatch):
    paper = {"abstract": "Text.", "date": "2026-11-16", "version": "1"}
    rows = [{**paper, "doi": f"10.1101/{i}", "title": f"T{i}", "category": c}
            for i, c in enumerate(["Zoology", "neuroscience", "Scientific Communication and Education", "cancer biology", ""])]
    body = {"messages": [{"total": len(rows)}], "collection": rows}
    serve(monkeypatch, {"/details/biorxiv/": body, "/details/medrxiv/": body})
    api = {"server": "biorxiv", "days": 1, "exclude_categories": biorxiv.EXCLUDED_CATEGORIES}
    assert [r["title"] for r in biorxiv.iter_openrxiv(api)] == ["T4", "T3", "T1"]  # 接口顺序反过来；没类目的留
    assert len(list(biorxiv.iter_openrxiv({"server": "medrxiv", "days": 1}))) == 5  # medRxiv 没配排除，全留
    assert set(biorxiv.EXCLUDED_CATEGORIES) == {
        "animal behavior and cognition", "ecology", "evolutionary biology", "plant biology", "zoology", "paleontology",
        "scientific communication and education"}


def test_the_pubmed_query_drops_vet_journals_without_asking_for_human_indexing():
    from fetch import catalog

    query = next(w for w in catalog.WATCHES if w["id"] == "pubmed-drug-trials")["request"]["query"]
    assert query.startswith(catalog._PUBMED_BASE) and '"Vet Rec"[ta]' in query and '"J Vet Intern Med"[ta]' in query
    assert "humans[Filter]" not in query and "[sb]" not in query  # 都按标引筛，新稿没标引会被筛掉；veterinary[sb] 已不存在
    assert not catalog._EXCLUDE_ANIMAL_ONLY and "animals[mh]" not in query  # 动物实验不排除；要排"只标动物"的把开关改 True
    assert catalog._PUBMED_NO_VET + " NOT (animals[mh] NOT humans[mh])" != query
    assert '"Med Mycol"[ta]' not in query and len(query) < 4000  # 人用药也读的刊留着；GET 网址不超长
