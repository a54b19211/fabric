"""M50：巨潮 A 股公告。不联网：列表接口、股票清单换成假响应，PDF 下载换成写一个小文件。
读法（表单字段、翻页、总数、北京时间日期）按 2026-12-01 的只读试读写。"""

import json
from datetime import datetime, timezone

import httpx
import pytest

from clean import identifiers as ids
from fetch import listed, rate, site_crawler, transport
from fetch.api_fields import to_result
from fetch.projection import project_record
from fetch.site_profiles import SITE_PROFILES
from fetch.sites import cninfo
from fetch.sources import read_public
from store.record_models import FabricError, FetchRequest, GroupInfo, GroupStart, ItemUnreadable

MIDNIGHT_1201 = 1796054400000  # 2026-12-01 00:00 北京时间


def _row(number, title="恒瑞医药公告", stamp=MIDNIGHT_1201, adjunct=True, code="600276"):
    return {"secCode": code, "secName": "恒瑞医药", "orgId": "gssh0600276", "announcementId": str(1000 + number),
            "announcementTitle": title, "announcementTime": stamp, "adjunctUrl": f"finalpage/2026-12-01/{1000 + number}.PDF" if adjunct else None,
            "adjunctSize": 131, "adjunctType": "PDF", "announcementTypeName": None}


COMPANIES = [{"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE", "cninfo_org_id": "gssh0600276"},
             {"code": "000661", "name_cn": "长春高新", "exchange": "SZSE", "cninfo_org_id": "gssz0000661"}]


class Site:
    """假的巨潮：按 stock 里的代码回页。pages[code] 是这家各页的行；total 默认是各页行数之和。"""

    def __init__(self, monkeypatch, pages=None, totals=None):
        self.pages = pages if pages is not None else {
            "600276": [[_row(i) for i in range(30)], [_row(30)]], "000661": [[_row(100, adjunct=False)]]}
        self.totals = totals or {}
        self.posts, self.gets, self.status, self.body = [], [], 200, None
        monkeypatch.setattr(transport, "post_form", self.post)
        monkeypatch.setattr(transport, "get", self.get)
        monkeypatch.setattr(rate, "wait", lambda *a, **k: None)

    def post(self, url, data, **kwargs):
        self.posts.append(dict(data))
        if self.status != 200:
            return httpx.Response(self.status, content=b"no", request=httpx.Request("POST", url))
        if self.body is not None:
            return httpx.Response(200, content=self.body, request=httpx.Request("POST", url))
        code = data["stock"].split(",")[0]
        pages = self.pages[code]
        number = data["pageNum"]
        rows = pages[number - 1] if number <= len(pages) else None
        total = self.totals.get(code, sum(len(p or []) for p in pages))
        body = {"totalAnnouncement": total, "hasMore": number < len(pages), "announcements": rows}
        return httpx.Response(200, content=json.dumps(body).encode(), request=httpx.Request("POST", url))

    def get(self, url, *args, **kwargs):
        self.gets.append(url)
        table = {"stockList": [{"code": "600276", "orgId": "gssh0600276", "zwjc": "恒瑞医药"},
                               {"code": "000661", "orgId": "gssz0000661", "zwjc": "长春高新"}]}
        return httpx.Response(200, content=json.dumps(table).encode(), request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def _own_org_cache(monkeypatch, tmp_path):
    monkeypatch.setenv(cninfo.CACHE_ENV, str(tmp_path / "org_ids.json"))


def _api(companies=COMPANIES, **extra):
    return {**SITE_PROFILES["cninfo"]["api"], "companies": companies, **extra}


def _read(api, start=0):
    return list(cninfo.fetch_cninfo_announcements(api, start))


def _records(items):
    return [i for i in items if isinstance(i, dict)]


def test_a_company_is_a_group_paged_until_there_is_no_more_and_gives_its_total_first(monkeypatch):
    site = Site(monkeypatch)
    items = _read(_api())
    assert [i for i in items if isinstance(i, GroupStart)] == [GroupStart(0), GroupStart(1)]
    info = [i for i in items if isinstance(i, GroupInfo)]
    assert [(i.key, i.site_total, i.skipped) for i in info] == [("600276", 31, 0), ("000661", 1, 0)]
    assert len(_records(items)) == 32 and not [i for i in items if isinstance(i, ItemUnreadable)]
    assert items.index(info[0]) == 1  # GroupStart 后马上是 GroupInfo，再是公告
    assert [p["pageNum"] for p in site.posts] == [1, 2, 1] and site.gets == []  # 名单里有机构编号：不读股票清单


def test_the_form_has_the_stock_with_org_id_the_market_column_and_the_date_window(monkeypatch):
    site = Site(monkeypatch)
    _read(_api(to_date="2026-12-01"))
    first, last = site.posts[0], site.posts[-1]
    assert first["stock"] == "600276,gssh0600276" and first["column"] == "sse" and first["pageSize"] == 30 and first["tabName"] == "fulltext"
    assert first["seDate"] == "2024-01-01~2026-12-01"
    assert last["stock"] == "000661,gssz0000661" and last["column"] == "szse"


def test_a_row_keeps_every_list_column_the_date_is_beijing_the_pdf_is_the_attachment_and_a_row_without_pdf_has_none(monkeypatch):
    Site(monkeypatch)
    items = _records(_read(_api()))
    first, no_pdf = items[0], items[-1]
    assert first["publish_date"] == "2026-12-01" and first["announcement_id"] == "1000" and first["record_key"] == "600276:1000"
    assert first["pdf_url"] == "http://static.cninfo.com.cn/finalpage/2026-12-01/1000.PDF"
    assert first["attachment_links"] == [{"url": first["pdf_url"], "name": "1000.PDF"}]
    assert first["adjunctSize"] == 131 and first["secCode"] == "600276"  # 列表行的栏目原样都在
    assert no_pdf["stock_code"] == "000661" and no_pdf["attachment_links"] == [] and no_pdf["pdf_url"] == ""
    parsed, kept = to_result("cninfo", SITE_PROFILES["cninfo"], first)
    assert parsed["publish_date"] == "2026-12-01" and parsed["extra"]["announcement_id"] == "1000" and parsed["extra"]["stock_code"] == "600276"
    assert "**adjunctUrl**: finalpage/2026-12-01/1000.PDF" in parsed["markdown"] and kept is first


def test_the_title_loses_html_tags():
    row = cninfo._parse_row({**_row(1, title="<em>恒瑞</em>医药&amp;公告")}, COMPANIES[0], SITE_PROFILES["cninfo"]["api"])
    assert row["title"] == "恒瑞 医药&公告" or row["title"] == "恒瑞医药&公告"


def test_the_same_announcement_for_two_companies_gets_two_records():
    a = cninfo._parse_row(_row(1), COMPANIES[0], SITE_PROFILES["cninfo"]["api"])
    b = cninfo._parse_row(_row(1), COMPANIES[1], SITE_PROFILES["cninfo"]["api"])
    assert a["record_key"] != b["record_key"]


def test_daily_reads_only_the_newest_page_of_each_company(monkeypatch):
    site = Site(monkeypatch)
    items = _read(_api(daily=True))
    assert [p["pageNum"] for p in site.posts] == [1, 1] and len(_records(items)) == 31
    assert [i.site_total for i in items if isinstance(i, GroupInfo)] == [31, 1]
    assert not [i for i in items if isinstance(i, ItemUnreadable)]  # 日常读不到底不算缺


def test_a_read_can_start_at_any_company_without_asking_for_the_ones_before(monkeypatch):
    site = Site(monkeypatch)
    items = _read(_api(), 1)
    assert [i for i in items if isinstance(i, GroupStart)] == [GroupStart(1)] and [p["stock"][:6] for p in site.posts] == ["000661"]


def test_fewer_rows_than_the_site_total_is_reported_unreadable_so_the_gap_does_not_vanish(monkeypatch):
    Site(monkeypatch, totals={"600276": 40})
    unread = [i for i in _read(_api()) if isinstance(i, ItemUnreadable)]
    assert len(unread) == 1 and unread[0].group == "600276" and "31/40" in unread[0].reason


def test_a_row_repeated_on_the_next_page_because_the_list_moved_is_stored_once(monkeypatch):
    Site(monkeypatch, pages={"600276": [[_row(i) for i in range(30)], [_row(29), _row(30)]], "000661": [[_row(100)]]}, totals={"600276": 31})
    items = _read(_api())
    assert len([r for r in _records(items) if r["stock_code"] == "600276"]) == 31 and not [i for i in items if isinstance(i, ItemUnreadable)]


def test_a_missing_org_id_is_filled_from_the_stock_list_with_one_request_and_an_unknown_one_is_unreadable(monkeypatch):
    site = Site(monkeypatch)
    names = [{"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE", "cninfo_org_id": None},
             {"code": "999999", "name_cn": "不存在", "exchange": "SSE", "cninfo_org_id": None},
             {"code": "000661", "name_cn": "长春高新", "exchange": "SZSE", "cninfo_org_id": "gssz0000661"}]
    items = _read(_api(names))
    assert len(site.gets) == 1 and site.posts[0]["stock"] == "600276,gssh0600276"
    unread = [i for i in items if isinstance(i, ItemUnreadable)]
    assert [u.group for u in unread] == ["999999"] and not [i for i in items if isinstance(i, GroupInfo) and i.key == "999999"]
    assert len(_records(items)) == 32  # 别的公司照读


@pytest.mark.parametrize("status", [403, 412, 429])
def test_a_refusal_stops_the_whole_read(monkeypatch, status):
    site = Site(monkeypatch)
    site.status = status
    with pytest.raises(FabricError) as stopped:
        _read(_api())
    assert stopped.value.code == "site_refused" and len(site.posts) == 1  # 第一家就停，不去读第二家


def test_a_web_page_instead_of_json_is_a_refusal(monkeypatch):
    site = Site(monkeypatch)
    site.body = b"<html>verify</html>"
    with pytest.raises(FabricError) as stopped:
        _read(_api())
    assert stopped.value.code == "site_refused"


def test_a_company_with_no_result_at_all_has_total_zero_and_null_rows_are_fine(monkeypatch):
    Site(monkeypatch, pages={"600276": [None], "000661": [[_row(1)]]}, totals={"600276": 0})
    items = _read(_api())
    assert [i.site_total for i in items if isinstance(i, GroupInfo)] == [0, 1] and len(_records(items)) == 1


def test_listed_companies_are_the_sse_and_szse_ones_and_there_is_no_fallback(monkeypatch, tmp_path):
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"version": "t", "cninfo": [{"code": "920047", "exchange": "BSE"}, *COMPANIES]}), encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(names))
    assert [c["code"] for c in listed.cninfo_companies()] == ["000661", "600276"]
    monkeypatch.setenv(listed.ENV, str(tmp_path / "none.json"))
    with pytest.raises(FabricError) as missing:
        _read({**SITE_PROFILES["cninfo"]["api"], "companies": None})
    assert missing.value.code == "listed_missing"


@pytest.fixture
def web(monkeypatch, tmp_path):
    site = Site(monkeypatch, pages={"600276": [[_row(1), _row(2)]], "000661": [[_row(3, adjunct=False)]]})
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"version": "t", "cninfo": COMPANIES}), encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(names))
    site.downloads = []

    def download(pdf_url, **kwargs):
        site.downloads.append(pdf_url)
        if site.download_error:
            raise ValueError(site.download_error)
        path = tmp_path / ("f" + str(abs(hash(pdf_url))))
        path.write_bytes(b"%PDF-1.4 synthetic " + pdf_url.encode())
        return {"uuid": "f", "local_path": str(path), "source_url": pdf_url, "file_ext": ".pdf", "skipped": False, "file_name": ""}

    site.download_error = None
    monkeypatch.setattr(site_crawler, "download_pdf", download)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")
    return site


def test_end_to_end_each_announcement_is_a_record_with_its_pdf_attached_and_the_company_code_is_in_facts(web):
    batch = read_public(FetchRequest(source_id="cninfo", query="records", max_records=100))
    assert not batch.get("error"), batch.get("error")
    counts = {c["key"]: c["site_total"] for c in batch["group_counts"]}
    assert counts == {"600276": 2, "000661": 1}
    pages = [r for r in batch["records"] if json.loads(r.raw_content)["role"] == "site_record"]
    attachments = [r for r in batch["records"] if json.loads(r.raw_content)["role"] == "attachment"]
    assert len(pages) == 3 and len(attachments) == 2 and len(web.downloads) == 2
    codes = sorted(project_record("cninfo", p)["facts"]["extra"]["stock_code"] for p in pages)
    assert codes == ["000661", "600276", "600276"]


def test_a_pdf_address_that_answers_with_a_web_page_stops_the_read_at_once(web):
    web.download_error = "html_page_not_a_file"
    batch = read_public(FetchRequest(source_id="cninfo", query="records", max_records=100))
    assert batch["error"]["code"] == "site_refused" and len(web.downloads) == 1


def test_a_refused_pdf_stops_at_the_first_one_not_the_third(web, monkeypatch):
    def refuse(pdf_url, **kwargs):
        web.downloads.append(pdf_url)
        raise httpx.HTTPStatusError("403", request=httpx.Request("GET", pdf_url), response=httpx.Response(403))

    monkeypatch.setattr(site_crawler, "download_pdf", refuse)
    batch = read_public(FetchRequest(source_id="cninfo", query="records", max_records=100))
    assert batch["error"]["code"] == "site_refused" and len(web.downloads) == 1


def test_the_catalog_has_cninfo_as_a_five_second_group_source_with_backfill_and_a_night_window():
    from fetch.catalog import spec
    from ops import recollect

    found = spec("cninfo")
    assert found.status == "active" and found.min_interval_seconds == 5.0 and found.incremental.by_group and found.backfill
    assert found.rate_group == "cninfo.com.cn"
    assert rate.group_for_url("http://static.cninfo.com.cn/finalpage/x.PDF").source_id == "cninfo"
    assert rate.group_for_url("http://www.cninfo.com.cn/new/hisAnnouncement/query").source_id == "cninfo"
    assert recollect.WINDOWS["cninfo"] == (22, 7)
    moment = datetime(2026, 12, 1, 13, 59, tzinfo=timezone.utc)  # 北京 21:59
    assert not recollect.window_open("cninfo", moment) and recollect.window_open("cninfo", moment.replace(hour=14, minute=0))


def test_post_form_goes_through_the_same_gate_and_counts_the_status(monkeypatch):
    waited, sent = [], {}
    monkeypatch.setattr(rate, "wait_for_url", waited.append)

    def handler(request):
        sent["method"], sent["body"] = request.method, request.content.decode()
        return httpx.Response(429 if len(waited) == 1 else 200, content=b"{}")

    transport.reset_sent()
    monkeypatch.setattr(transport, "pause", lambda seconds: None)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = transport.post_form("http://www.cninfo.com.cn/x", {"a": "1", "b": "中"}, client=client)
    assert response.status_code == 200 and sent["method"] == "POST" and sent["body"].startswith("a=1&b=")
    assert len(waited) == 2 and transport.SENT["requests"] == 2 and transport.SENT["status"] == {"429": 1, "200": 1}  # 重发前也等限速


@pytest.mark.parametrize("text,expected", [
    ("证券代码：600276 证券简称：恒瑞医药 公告编号：临2024-032\n江苏恒瑞医药股份有限公司", ["临2024-032"]),
    ("公告编号：2024-065", ["2024-065"]),
    ("公告编号：２０２５－０１７", ["2025-017"]),
    ("公告编号 : 临 2024 - 032", ["临2024-032"]),
    ("无编号的公告正文", []),
])
def test_announcement_no_is_taken_from_the_head_of_the_announcement(text, expected):
    assert [h["value"] for h in ids.extract(text) if h["kind"] == "announcement_no"] == expected


def test_announcement_no_is_not_taken_from_past_the_first_600_characters():
    assert not [h for h in ids.extract("甲" * 600 + "公告编号：2024-065") if h["kind"] == "announcement_no"]
    assert ids.normalize("announcement_no", "公告编号：临2024-032") == "临2024-032"


def test_a_resumed_company_jumps_to_the_page_of_the_resume_position_and_gives_placeholders_before_it(monkeypatch):
    """续读位置在这家第 45 条：第 1 页只取总数，跳到第 2 页；前 30 条给 None 占位（读取方丢掉），不重翻第 1 页的 30 条。"""
    site = Site(monkeypatch, pages={"600276": [[_row(i) for i in range(30)], [_row(30 + i) for i in range(30)], [_row(60 + i) for i in range(10)]],
                                    "000661": [[_row(100)]]})
    items = _read(_api(group_resume_at=45))
    assert [p["pageNum"] for p in site.posts] == [1, 2, 3, 1]
    assert items[2:32] == [None] * 30 and len(_records(items)) == 41 and not [i for i in items if isinstance(i, ItemUnreadable)]
    assert _records(items)[0]["announcement_id"] == "1030"
    site.posts.clear()
    _read(_api(group_resume_at=10))  # 续读位置在第 1 页里：不跳
    assert [p["pageNum"] for p in site.posts] == [1, 2, 3, 1]
    site.posts.clear()
    _read(_api(group_resume_at=45), 1)  # 续读位置只对续读的那一家（第 start 家）有效
    assert [p["stock"][:6] for p in site.posts] == ["000661"]


def test_the_coverage_row_of_cninfo_is_left_alone_when_there_is_no_listed_file(monkeypatch, tmp_path):
    """名单还没放进来时，对账表和路由不能因为巨潮没有名单整张打不出来：这一行照原样（没读过）。"""
    from fetch import coverage

    monkeypatch.setenv(listed.ENV, str(tmp_path / "none.json"))
    watch = next(w for w in __import__("fetch.source_refresh", fromlist=["x"]).catalog_watches() if w.id == "cninfo")
    row = {"watch_id": "cninfo", "stored": 0, "verdict": "not_read"}
    assert coverage.with_groups(None, watch, {"total_from": "site"}, {}, row) is row


def test_the_stock_list_is_read_once_and_then_the_org_ids_come_from_the_cache(monkeypatch):
    """回填一段一段读：缺机构编号的公司，第一段读股票清单并存下来，后面的段不再发这个请求。"""
    site = Site(monkeypatch)
    names = [{"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE", "cninfo_org_id": None}]
    _read(_api(names))
    _read(_api(names))
    assert len(site.gets) == 1 and site.posts[0]["stock"] == site.posts[-1]["stock"] == "600276,gssh0600276"
    names.append({"code": "999999", "name_cn": "不存在", "exchange": "SSE", "cninfo_org_id": None})  # 缓存里没有的代码：再读一次清单
    _read(_api(names))
    assert len(site.gets) == 2
