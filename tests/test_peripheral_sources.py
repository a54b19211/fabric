"""外围来源修复（2026-12-02）：arXiv 的 User-Agent 和"低优/外围"标签、Roche 按（年份、页）续读和日常只读首页、
PubMed 的 ESearch 9,999 条上限和 EFetch 校验失败的重试与记账、动物实验标签、橙皮书整份文件的药名和企业。不联网。"""

import json

import httpx
import pytest

from fetch import catalog, rate, site_crawler, transport
from fetch.projection import PRECLINICAL_ANIMAL, project_record
from fetch.sources import ESEARCH_LIMIT, read_public
from store.record_models import ArchiveRecord, FetchContinuation, FetchRequest

ATOM_EMPTY = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'


def test_arxiv_requests_carry_a_named_user_agent(monkeypatch):
    from fetch.sites import arxiv

    seen = []
    monkeypatch.setattr(transport, "get", lambda url, params, **kw: seen.append(kw) or httpx.Response(
        200, content=ATOM_EMPTY, request=httpx.Request("GET", url)))
    assert list(arxiv.iter_arxiv({"search_query": "cat:q-bio.*"})) == []
    agent = seen[0]["headers"]["User-Agent"]
    assert agent == arxiv.USER_AGENT and "python-httpx" not in agent and "@" not in agent


def test_arxiv_is_labelled_peripheral_and_left_out_of_search_unless_named(monkeypatch):
    from store import retrieval
    from store.index_publication import IndexTarget

    assert catalog.PERIPHERAL in catalog.spec("arxiv").labels and not catalog.spec("pubmed").labels
    made = [IndexTarget(source_instance="fabric", source_id=s, is_demo=False, knowledge_base_id="kb", source_scope="literature")
            for s in ("arxiv", "pubmed")]
    monkeypatch.setattr(retrieval.index, "targets", lambda: made)
    assert [t.source_id for t in retrieval._configured_targets((), (), None)] == ["pubmed"]
    assert [t.source_id for t in retrieval._configured_targets(("arxiv",), (), None)] == ["arxiv"]


def test_fda_gov_requests_are_spaced_3_5_to_5_seconds():
    found = rate.group_for_url("https://www.fda.gov/news-events/fda-newsroom/press-announcements")
    assert (found.min_interval_seconds, found.min_interval_seconds + found.interval_spread) == (3.5, 5.0)


# ——Roche——

class _Page:
    def __init__(self, status=200, body=""):
        self.status, self.body = status, body

    def css(self, selector):
        return [self] if self.body and selector == "article" else []

    def get_all_text(self, **kwargs):
        return self.body


def _roche(monkeypatch, listing):
    """listing：列表页网址 → 这一页的文章网址；没列的页是空页。返回打开过的列表页网址。"""
    from fetch.extractors.roche import roche_web_fetcher as fetcher

    api = site_crawler.SITE_PROFILES["roche"]["api"]
    for name, value in {"year_start": 2026, "year_end": 2025}.items():
        monkeypatch.setitem(api, name, value)
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    opened = []

    def fetch(url, **kwargs):
        if "#/year/" in url:
            opened.append(url)
            page = _Page()
            page.url = url
            return page
        return _Page(200, "Roche today announced new data. " * 20)

    def parse(page, collected, year, number):
        return [{"title": "T " + u[-1], "source_url": u, "publish_date": "2026-11-10"} for u in listing.get(page.url, [])]

    monkeypatch.setattr(fetcher.StealthyFetcher, "fetch", staticmethod(fetch))
    monkeypatch.setattr(fetcher, "_parse_list_page", parse)
    return opened


LIST = "https://www.roche.com/media/releases#/year/{}/page/{}"
ART = "https://www.roche.com/media/releases/{}"


def test_roche_resumes_at_the_list_page_where_it_stopped_not_from_page_one(monkeypatch):
    listing = {LIST.format(2026, 1): [ART.format("a"), ART.format("b")], LIST.format(2026, 2): [ART.format("c"), ART.format("d")]}
    opened = _roche(monkeypatch, listing)
    first = read_public(FetchRequest(source_id="roche", query="records", max_records=3))
    assert [json.loads(r.raw_content)["url"] for r in first["records"]] == [ART.format(x) for x in "abc"]
    cursor = json.loads(first["next_continuation"]["cursor"])
    assert cursor["nx"] == LIST.format(2026, 2) and cursor["row"] == 1 and first["stop_reason"] == "record_budget"
    opened.clear()
    second = read_public(FetchRequest(source_id="roche", query="records", max_records=3,
                                      continuation=FetchContinuation(**first["next_continuation"])))
    assert opened[0] == LIST.format(2026, 2)  # 不再从今年第 1 页重翻
    assert [json.loads(r.raw_content)["url"] for r in second["records"]] == [ART.format("d")]
    assert second["upstream_pagination_exhausted"]


def test_an_old_style_roche_cursor_is_still_accepted_and_a_foreign_list_address_is_not(monkeypatch):
    _roche(monkeypatch, {LIST.format(2026, 1): [ART.format("a")]})
    old = read_public(FetchRequest(source_id="roche", query="records", continuation=FetchContinuation(
        cursor=json.dumps({"i": 0, "a": 0, "p": 0}), read_count=0)))
    assert old["error"] is None and len(old["records"]) == 1
    bad = read_public(FetchRequest(source_id="roche", query="records", continuation=FetchContinuation(
        cursor=json.dumps({"i": 0, "a": 0, "p": 0, "nx": "https://example.org/x", "row": 0}), read_count=0)))
    assert bad["error"]["code"] == "invalid_cursor"


@pytest.mark.parametrize("listing, pages", [
    ({LIST.format(2026, 1): [ART.format("a")], LIST.format(2026, 2): [ART.format("b")]}, [LIST.format(2026, 1)]),
    ({LIST.format(2025, 1): [ART.format("a")]}, [LIST.format(2026, 1), LIST.format(2025, 1)]),  # 年初：今年还没有
])
def test_roche_daily_increment_reads_only_the_first_page(monkeypatch, listing, pages):
    from fetch.extractors.roche import roche_web_fetcher as fetcher

    opened = _roche(monkeypatch, listing)
    api = {**site_crawler.SITE_PROFILES["roche"]["api"], "daily": True}
    assert len(list(fetcher.iter_roche_web(api))) == 1 and opened == pages


# ——PubMed——

def _article(pmid, mesh=(), types=("Journal Article",)):
    heads = "".join(f"<MeshHeading><DescriptorName>{m}</DescriptorName></MeshHeading>" for m in mesh)
    kinds = "".join(f"<PublicationType>{t}</PublicationType>" for t in types)
    return (f'<PubmedArticle><MedlineCitation><PMID Version="1">{pmid}</PMID><Article><ArticleTitle>T {pmid}</ArticleTitle>'
            f"<Abstract><AbstractText>A {pmid}.</AbstractText></Abstract>"
            f"<PublicationTypeList>{kinds}</PublicationTypeList></Article>"
            f"{'<MeshHeadingList>' + heads + '</MeshHeadingList>' if heads else ''}</MedlineCitation>"
            f'<PubmedData><ArticleIdList><ArticleId IdType="pubmed">{pmid}</ArticleId></ArticleIdList></PubmedData></PubmedArticle>')


class _Eutils:
    """ESearch 给 ids；EFetch 只回 have 里的篇（模拟 EFetch 少回、校验不过）。"""

    def __init__(self, monkeypatch, ids, have, count=100_000):
        self.ids, self.have, self.count, self.calls = ids, have, count, []
        monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
        monkeypatch.setenv("DATAFABRIC_PUBMED_FULLTEXT", "0")
        real = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(self.handle), **kw))

    def handle(self, request):
        params = dict(request.url.params)
        self.calls.append(params)
        if request.url.path.endswith("esearch.fcgi"):
            return httpx.Response(200, json={"esearchresult": {"count": str(self.count), "idlist": self.ids}})
        asked = params["id"].split(",")
        return httpx.Response(200, text="<PubmedArticleSet>" + "".join(_article(p) for p in asked if p in self.have)
                              + "</PubmedArticleSet>")


def _pubmed(start=None, max_records=50):
    cont = None if start is None else FetchContinuation(cursor=json.dumps({"i": start, "a": 0}), read_count=start)
    return read_public(FetchRequest(source_id="pubmed", query="x", max_records=max_records, continuation=cont))


def test_pubmed_stops_cleanly_at_the_esearch_limit(monkeypatch):
    web = _Eutils(monkeypatch, ["1"], {"1"})
    at_limit = _pubmed(ESEARCH_LIMIT)
    assert web.calls == [] and at_limit["error"] is None and at_limit["upstream_pagination_exhausted"]
    assert at_limit["search_capped"] and at_limit["next_continuation"] is None
    near = _pubmed(ESEARCH_LIMIT - 1)  # 最后一页：retmax 缩到上限以内，读完算到底
    assert web.calls[0]["retmax"] == "1" and near["search_capped"] and near["upstream_pagination_exhausted"]


def test_an_efetch_that_keeps_missing_an_article_is_retried_then_skipped_and_counted(monkeypatch):
    web = _Eutils(monkeypatch, ["1", "2", "3"], {"1", "3"})
    batch = _pubmed(0, max_records=3)
    assert batch["error"] is None and [r.source_record_id for r in batch["records"]] == ["1", "3"]
    assert [row["pmid"] for row in batch["skipped_items"]] == ["2"] and "EFetch" in batch["skipped_items"][0]["reason"]
    efetch = [c["id"] for c in web.calls if "id" in c]
    assert efetch == ["1,2,3", "1,2,3", "1", "2", "3"]  # 整批两次，再逐条
    assert json.loads(batch["next_continuation"]["cursor"]) == {"i": 3, "a": 0}


@pytest.mark.parametrize("mesh, types, labels", [
    (("Animals", "Mice", "Neoplasms"), ("Journal Article",), [PRECLINICAL_ANIMAL]),
    (("Animals", "Humans", "Cell Line, Tumor"), ("Journal Article",), [PRECLINICAL_ANIMAL]),  # 人源细胞不影响
    (("Animals", "Humans"), ("Journal Article", "Review"), []),  # 综述
    (("Animals", "Humans"), ("Clinical Trial, Phase I",), []),  # 临床试验
    (("Animals",), ("Case Reports",), []),
    (("Humans",), ("Journal Article",), []),
    ((), ("Journal Article",), []),  # 还没标引：判不出，不打
])
def test_pubmed_preclinical_articles_are_labelled_not_dropped(mesh, types, labels):
    item = ArchiveRecord(source_record_id="9", record_kind="document", raw_content=_article("9", mesh, types),
                         raw_media_type="application/xml")
    assert project_record("pubmed", item)["facts"]["labels"] == labels


def test_old_pubmed_versions_get_the_label_when_read_from_the_raw_with_the_same_rule():
    from datetime import datetime, timezone

    from store.record_models import VersionRecord

    raw = _article("9", ("Animals", "Rats"))
    projected = project_record("pubmed", ArchiveRecord(source_record_id="9", record_kind="document", raw_content=raw,
                                                       raw_media_type="application/xml"))
    old_facts = {k: v for k, v in projected["facts"].items() if k != "labels"}  # 12-02 以前存的版本没有 labels
    now = datetime.now(timezone.utc)
    record = VersionRecord.model_validate({
        "source_id": "pubmed", "source_record_id": "9", "version_id": "a" * 64, "record_kind": "document",
        "is_demo": False, "title": "T 9", "raw_content": raw, "raw_media_type": "application/xml", "raw_sha256": "b" * 64,
        "clean_text": "T 9", "facts": old_facts, "field_locators": {}, "first_seen_at": now, "received_at": now,
        "availability_proof": {"kind": "unverified"}, "published_seq": 1})
    assert record.facts["labels"] == [PRECLINICAL_ANIMAL] and "labels" in record.field_locators


def test_orangebook_file_records_carry_drug_name_and_manufacturer():
    from fetch.sites.fda import file_orangebook

    product = {"Appl_Type": "N", "Appl_No": "021234", "Product_No": "001", "Trade_Name": "ZED", "Applicant": "ACME",
               "Applicant_Full_Name": "ACME INC", "Ingredient": "ZEDINE", "Approval_Date": "Jan 02, 2005"}
    row = next(file_orangebook.build_records({"products": [product], "patent": [], "exclusivity": []}))
    assert (row["structured_data"]["drug_name"], row["structured_data"]["manufacturer"]) == ("ZED", "ACME INC")
