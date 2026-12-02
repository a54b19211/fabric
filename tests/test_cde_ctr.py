"""M56：药物临床试验登记与信息公示平台（cde_ctr）——列表页和详情页特解、翻页到最后一页就停、站上总数进回执、随机间隔、清洗层删联系人行。

不连库、不出网：页面是 tests/fixtures/site_pages/cde_ctr_*.html（2026-12-01 探路页面，联系人的姓名、电话、手机、邮箱、地址、邮编已换成假的）；
浏览器和限速换成替身。"""

import json
import re
from pathlib import Path

import pytest
from scrapling.parser import Selector

from clean import clean_text as ct
from fetch import catalog, pagination, plates, rate, site_crawler, transport
from fetch.extractors import cde_ctr
from fetch.page_parser import route_webpage
from fetch.site_profiles import SITE_PROFILES
from fetch.source_refresh import scheduled_watches
from fetch.sources import read_public
from store.record_models import FetchRequest

FIXTURES = Path(__file__).parent / "fixtures" / "site_pages"
START = "https://www.chinadrugtrials.org.cn/clinicaltrials.searchlist.dhtml"
CONTACT_VALUES = ("测试联系人", "000-00000000", "test@example.invalid", "测试省-测试市-测试路0号", "000000")  # 样例里手机号一栏是空的


def page_of(name) -> Selector:
    return Selector((FIXTURES / f"cde_ctr_{name}.html").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(rate, "wait", lambda *a, **k: None)
    transport.reset_sent()


# ---- 列表页 ----------------------------------------------------------------------------------------------


def test_the_first_list_page_gives_twenty_detail_urls_and_the_site_total():
    page = page_of("list_first")
    urls = cde_ctr.list_urls(page)
    assert len(urls) == 20 and len(set(urls)) == 20  # 每行有五个链接，只算一个
    assert urls[0] == cde_ctr.DETAIL_URL + "ed1626c7efa544ab968db2b9e6f16e7f"
    assert cde_ctr.list_total(page) == 37433


def test_the_last_list_page_has_thirteen_rows_and_an_old_registration_has_a_short_id():
    page = page_of("list_last")
    urls = cde_ctr.list_urls(page)
    assert len(urls) == 13 and urls[0] == cde_ctr.DETAIL_URL + "122_p"
    assert 1871 * 20 + 13 == cde_ctr.list_total(page)


def test_a_list_page_without_the_pager_has_no_total():
    assert cde_ctr.list_total(Selector("<html><body>没有分页栏</body></html>")) is None


# ---- 详情页 ----------------------------------------------------------------------------------------------


def test_detail_ctr20262669_gives_the_fields_the_card_asks_for():
    got = cde_ctr.extract_ctr_detail(page_of("detail_new"))
    extra = got["extra"]
    assert extra["registry_no"] == "CTR20262669" and extra["trial_status"] == "进行中"
    assert extra["first_public_date"] == "2026-07-13" == got["publish_date"]
    assert extra["applicant_name"] == "福建盛迪医药有限公司" and extra["drug_name"] == "瑞普泊肽注射液"
    assert extra["drug_type"] == "化学药物" and extra["accept_no"] == "企业选择不公示"
    assert extra["protocol_no"] == "HRS9531-311" and extra["trial_phase"] == "III期"
    assert extra["indication"] == "肥胖合并膝骨关节炎"
    assert extra["title_professional"].startswith("在肥胖合并膝骨关节炎") and extra["title_plain"].endswith("III期临床研究")
    assert got["title"] == extra["title_professional"]
    assert extra["trial_drugs"][0] == {"name_cn": "瑞普泊肽注射液", "name_en": "Ribupatide injection", "trade_name": "NA",
                                       "dosage_form": "注射剂", "strength": "3 mL:12 mg/支、3 mL:24 mg/支、3 mL:30 mg/支"}
    assert extra["control_drugs"][0]["name_en"] == "Placebo"
    assert "related_regnos" not in extra and "former_names" not in extra  # 页面上是空的：键不写


def test_detail_with_two_trial_drugs_and_two_control_drugs_gives_one_entry_per_row():
    extra = cde_ctr.extract_ctr_detail(page_of("detail_two_drugs"))["extra"]
    assert [d["name_en"] for d in extra["trial_drugs"]] == ["HRS-4729 Injection", "HRS9531 Injection"]
    assert [d["name_cn"] for d in extra["control_drugs"]] == ["HRS-4729安慰剂", "HRS9531安慰剂"]
    assert extra["trial_drugs"][1]["strength"] == "3mL:12mg；3mL:24mg；3mL:30mg"
    assert extra["applicant_name"] == "福建盛迪医药有限公司/北京拓界生物医药科技有限公司/江苏恒瑞医药股份有限公司"
    assert "用法用量" not in json.dumps(extra, ensure_ascii=False) and "用药时程" not in json.dumps(extra, ensure_ascii=False)


def test_an_old_registration_with_fewer_labels_still_reads_and_the_related_numbers_are_split():
    got = cde_ctr.extract_ctr_detail(page_of("detail_old"))
    extra = got["extra"]
    assert extra["registry_no"] == "CTR20130002" and extra["related_regnos"] == "CTR20131300"
    assert extra["related_regno_list"] == ["CTR20131300"]
    assert [d["name_cn"] for d in extra["trial_drugs"]] == ["ACZ885"] * 3 and "name_en" not in extra["trial_drugs"][0]
    assert extra["trial_phase"] == "III期"


def test_a_strength_with_a_full_width_colon_is_kept_as_written():
    html = (FIXTURES / "cde_ctr_detail_two_drugs.html").read_text(encoding="utf-8")
    assert html.count("规格:3mL:30mg；3mL:60mg") == 1
    got = cde_ctr.extract_ctr_detail(Selector(html.replace("规格:3mL:30mg；3mL:60mg", "规格:10mL：90mg")))["extra"]
    assert got["trial_drugs"][0]["strength"] == "10mL：90mg"  # 值里的全角冒号不改成半角
    assert cde_ctr._kv(["中文通用名：安慰剂", "规格:10mL：90mg"]) == {"中文通用名": "安慰剂", "规格": "10mL：90mg"}


def test_the_former_names_are_taken_from_the_drug_name_cell():
    html = (FIXTURES / "cde_ctr_detail_two_drugs.html").read_text(encoding="utf-8")
    assert html.count("曾用名:") == 1
    got = cde_ctr.extract_ctr_detail(Selector(html.replace("曾用名:", "曾用名:HRS-4729、ABC-1")))["extra"]
    assert got["drug_name"] == "HRS-4729注射液" and got["former_names"] == ["HRS-4729", "ABC-1"]


def test_every_label_and_value_is_in_the_body_in_page_order_and_the_moving_counter_is_not():
    body = cde_ctr.extract_ctr_detail(page_of("detail_two_drugs"))["body_text"]
    assert "目前是第" not in body and "下一个试验" not in body
    order = ["**登记号**: CTR20262382", "## 二、申请人信息", "**联系人姓名**: 测试联系人", "### 4、试验分组", "**试验药**:", "**对照药**:",
             "**主要终点指标及评价时间**:", "**姓名**: 王五", "### 2、各参加机构信息"]
    positions = [body.index(text) for text in order]
    assert positions == sorted(positions)
    assert "用法用量:按方案规定使用" in body  # 用法用量、用药时程只在正文里
    assert "1. 福建盛迪医药有限公司" in body  # 申请人名称只读输入框里的值


def test_the_same_page_read_twice_gives_the_same_text():
    assert cde_ctr.extract_ctr_detail(page_of("detail_new")) == cde_ctr.extract_ctr_detail(page_of("detail_new"))


def test_a_page_without_a_registry_number_fails_instead_of_storing_half_a_page():
    with pytest.raises(RuntimeError):
        cde_ctr.extract_ctr_detail(Selector("<html><body><p>访问受限</p></body></html>"))
    with pytest.raises(RuntimeError):
        cde_ctr.extract_ctr_detail(Selector('<html><body><div id="accordion"><p>空</p></div></body></html>'))


def test_no_contact_value_becomes_a_field():
    for name in ("detail_new", "detail_old", "detail_two_drugs"):
        extra = cde_ctr.extract_ctr_detail(page_of(name))["extra"]
        dumped = json.dumps(extra, ensure_ascii=False)
        assert not any(value in dumped for value in CONTACT_VALUES), name
        assert not re.search(r"[0-9]{11}|@", dumped), name
        assert not any("联系人" in key or key in ("phone", "email", "address", "postcode") for key in extra), name


# ---- 原件照存、清洗层删联系人行 --------------------------------------------------------------------------------


def test_the_stored_text_keeps_the_contacts_and_the_clean_text_drops_them():
    parsed = route_webpage({"url": cde_ctr.DETAIL_URL + "x", "page": page_of("detail_two_drugs"), "uuid": "u"}, site_key="cde_ctr")
    assert parsed["parse_method"] == "css_extract" and parsed["extra"]["registry_no"] == "CTR20262382"
    markdown = parsed["markdown"]
    assert markdown.startswith("# 评价HRS-4729注射液") and all(v in markdown for v in CONTACT_VALUES)
    cleaned = ct.clean_markdown(markdown, source_id="cde_ctr")
    assert not any(value in cleaned["text"] for value in CONTACT_VALUES)
    assert "**姓名**: 王五" in cleaned["text"] and "**单位名称**: 北京清华长庚医院" in cleaned["text"]  # 研究者姓名、单位照留
    assert "北京清华长庚医院 | 王五 | 中国" in cleaned["text"] and "**申请人名称**: 福建盛迪医药有限公司" in cleaned["text"]
    assert cleaned["warnings"] == ["excluded_by_rule:" + ct.CONTACT_RULE]
    assert "测试联系人" in ct.clean_markdown(markdown, source_id="nmpa")["text"]  # 只有这个来源用这条规则


# ---- 翻页：直到最后一页就停，站上总数进回执 --------------------------------------------------------------------


def test_the_list_walk_stops_after_the_last_page_and_reports_the_site_total(monkeypatch):
    monkeypatch.setitem(SITE_PROFILES["cde_ctr"], "page_size", 18717)  # 两页放得下 37433 条
    asked = []
    driver = pagination.make_driver("cde_ctr", SITE_PROFILES["cde_ctr"], START)
    driver._fetch = lambda url: asked.append(url) or {"page": page_of("list_first")}
    urls = list(driver.iter_detail_urls())
    assert asked == [START + "?currentpage=1", START + "?currentpage=2"]
    assert len(urls) == 40 and driver.total == 37433  # 重复的网址由读取方认（pager_overlap），驱动不管


def test_a_site_without_the_total_hook_still_walks_by_max_pages(monkeypatch):
    profile = dict(SITE_PROFILES["cde_ctr"], list_total=None, max_pages=3)
    asked = []
    driver = pagination.make_driver("cde_ctr", profile, START)
    driver.site_cfg = profile
    driver._fetch = lambda url: asked.append(url) or {"page": page_of("list_first")}
    list(driver.iter_detail_urls())
    assert len(asked) == 3 and driver.total is None


# ---- 整条读取：列表加详情，用现成的列表页读法 ------------------------------------------------------------------


def stub_site(monkeypatch, tmp_path, broken=()):
    """列表第 1、2 页是两张样例列表；详情页轮流用三张样例详情，broken 里的编号读不出来。"""
    details = [page_of("detail_new"), page_of("detail_old"), page_of("detail_two_drugs")]
    lists = {1: page_of("list_first"), 2: page_of("list_last")}
    opened = []

    def list_page(url, **kwargs):
        return {"page": lists[int(url.rsplit("=", 1)[1])]}

    def detail(url, **kwargs):
        transport.wait(url)
        opened.append(url)
        if url.rsplit("=", 1)[-1] in broken:
            raise RuntimeError("HTTP 500")
        transport.note_status(200)
        return {"page": details[len(opened) % 3], "url": url, "uuid": "u", "timestamp": "t", "cookies": []}

    monkeypatch.setitem(SITE_PROFILES["cde_ctr"], "page_size", 18717)
    monkeypatch.setattr(pagination, "fetch_page", list_page)
    monkeypatch.setattr(site_crawler, "fetch_page", detail)
    monkeypatch.setattr(site_crawler, "_store_root", lambda: tmp_path / "store")
    return opened


def read_all(records=100):
    return read_public(FetchRequest(source_id="cde_ctr", query=START, max_records=records))


def test_a_whole_read_stores_one_record_per_listed_row_with_the_page_html_and_the_total(monkeypatch, tmp_path):
    opened = stub_site(monkeypatch, tmp_path)
    got = read_all()
    assert got["source_total"] == 37433 and got["rows_listed"] == len(got["records"]) == 33 == len(opened)
    assert got["upstream_pagination_exhausted"] is True and got["bottom_reached"] is True and got["unread_items"] == []
    first = json.loads(got["records"][0].raw_content)
    assert first["role"] == "web_capture" and first["url"] == cde_ctr.DETAIL_URL + "ed1626c7efa544ab968db2b9e6f16e7f"
    assert "<html" in first["html"] and first["parsed"]["extra"]["registry_no"].startswith("CTR")
    assert got["records"][0].source_record_id == first["url"]


def test_a_detail_page_that_cannot_be_read_is_listed_as_unread_and_the_read_goes_on(monkeypatch, tmp_path):
    stub_site(monkeypatch, tmp_path, broken={"122_p"})
    got = read_all()
    assert [item["url"] for item in got["unread_items"]] == [cde_ctr.DETAIL_URL + "122_p"]
    assert len(got["records"]) == 32 and got["rows_listed"] == 33 and got["bottom_reached"] is True


# ---- 来源目录、间隔 --------------------------------------------------------------------------------------------


def test_the_source_is_readable_but_not_in_the_default_schedule_and_not_slower_than_the_cde_reads(monkeypatch):
    spec = catalog.spec("cde_ctr")
    assert spec.fetchable and spec.rate_group == "chinadrugtrials.org.cn" and "cde_ctr" not in catalog.DEFAULT_CLOSED  # 可读开关是开的
    monkeypatch.delenv("DATAFABRIC_WATCHES", raising=False)
    monkeypatch.delenv("DATAFABRIC_TIERS", raising=False)
    assert plates.tier_of("cde-ctr") == "should" and "cde-ctr" not in {w.id for w in scheduled_watches()}  # 定时默认不读
    monkeypatch.setenv("DATAFABRIC_TIERS", "must,should")
    assert "cde-ctr" in {w.id for w in scheduled_watches()}
    assert spec.min_interval_seconds == 8.0 and spec.interval_spread == 7.0
    assert spec.min_interval_seconds >= catalog.spec("cde").min_interval_seconds
    watch = next(w for w in catalog.WATCHES if w["id"] == "cde-ctr")
    assert watch["request"]["query"] == START and watch["request"]["query"] in SITE_PROFILES["cde_ctr"]["start_urls"]


def test_the_interval_is_random_between_eight_and_fifteen_seconds(monkeypatch, tmp_path):
    monkeypatch.undo()  # 这条要真的限速代码：不要上面的替身
    monkeypatch.setenv("DATAFABRIC_RATE_DIR", str(tmp_path))
    slept, picked = [], []
    monkeypatch.setattr(rate.time, "sleep", slept.append)
    monkeypatch.setattr(rate.random, "uniform", lambda low, high: picked.append((low, high)) or 3.0)
    rate.wait("chinadrugtrials.org.cn", 8.0, 7.0)
    rate.wait("chinadrugtrials.org.cn", 8.0, 7.0)
    assert picked == [(0, 7.0), (0, 7.0)] and len(slept) == 1 and 10.5 < slept[0] <= 11.0
    rate.wait("other.example", 2.0)  # 不给 spread：老样子，固定间隔，不取随机数
    assert len(picked) == 2


# ---- 邮箱、电话不管填在哪一栏都去掉（12-02 产品定）----------------------------------------------------------


def test_emails_and_phones_are_removed_wherever_they_sit_and_names_and_organisations_stay():
    page = ("# 某试验\n\n**登记号**: CTR20240001\n\n**职称**: 主任医师 test@example.invalid\n\n"
            "**研究者姓名**: 测试研究者\n\n**单位名称**: 测试医院\n\n**试验方案编号**: 2024-0123\n\n"
            "**备注**: 联系 010-00000000转12 或 13800000000 或 (021)00000000 或 400-000-0000。\n\n"
            "| 药物 | 联系 |\n| --- | --- |\n| 测试药 | test@example.invalid |\n")
    got = ct.clean_markdown(page, source_id="cde_ctr")
    body = got["text"]
    for gone in ("@", "010-00000000", "13800000000", "(021)", "400-000-0000"):
        assert gone not in body
    for kept in ("CTR20240001", "主任医师", "测试研究者", "测试医院", "2024-0123", "测试药"):
        assert kept in body
    assert "excluded_by_rule:" + ct.CONTACT_RULE in got["warnings"]
    for seg in got["segments"]:  # 每段仍是原文里的连续区间
        src = seg["source"]
        assert page[src["start"]:src["end"]].strip() and src["end"] <= len(page)


def test_a_follow_up_contact_sentence_in_the_protocol_is_not_contact_information():
    page = "# 某试验\n\n**试验目的**: 受试者须留一名随访联系人，由研究者在入组时登记；登记号 CTR20240002，第 2024-05-01 次访视。\n"
    assert ct.clean_markdown(page, source_id="cde_ctr")["text"].endswith("次访视。")
    assert ct.clean_markdown(page, source_id="cde_ctr")["warnings"] == []


def test_other_sources_keep_their_emails():
    page = "# 公告\n\n咨询邮箱 test@example.invalid\n"
    assert "test@example.invalid" in ct.clean_markdown(page, source_id="pubmed")["text"]  # 名单外的来源不动
