"""CDE 信息公开列表数据的一行 → 记录（fetch/extractors/cde_lists.py）。行取自 2026-11-24 站上实际返回的数据。"""

from fetch.extractors import cde_lists
from fetch.json_list import JsonListDriver
from fetch.site_profiles import SITE_PROFILES
from store.record_models import DupRow


def test_acceptance_row_keeps_raw_values_and_re_registration_numbers():
    row = {"companys": "Sanofi Winthrop Industrie;SANOFI WINTHROP INDUSTRIE；SANOFI S.r.l.;/;",
           "createdate": "2026-11-24", "acceptidCODE": "e514", "acceptid": "JYHZ2600309",
           "drgnamecn": "盐酸胺碘酮注射液", "drugtype": "化药", "applytype": "进口再注册", "ROW_ID": 1}
    key, title, date, fields = cde_lists.acceptance_row(row)
    assert key == "JYHZ2600309" and date == "2026-11-24"
    assert title == "受理品种信息：盐酸胺碘酮注射液（JYHZ2600309）"
    assert fields["企业名称"] == row["companys"]  # 原样，规范化在清洗层
    assert "ROW_ID" not in fields and "acceptidCODE" not in fields


def test_row_without_acceptance_number_falls_back_to_site_code():
    row = {"acceptid": "无", "drgnamecn": "Daraxonrasib片", "company": "百济神州", "noticeDate": "2026-11-09",
           "noticeType": 2, "applyDate": "2026-11-06", "pridCODE": "4e14"}
    key, _, date, fields = cde_lists.priority_row(row)
    assert key == "pridCODE:4e14|2026-11-06"
    assert fields["受理号"] == "无" and fields["公示阶段"] == "已纳入" and date == "2026-11-09"


def test_same_acceptance_number_applied_twice_gives_two_records():
    base = {"acceptid": "CXSL2300094", "drgnamecn": "SYS6010", "company": "石药", "noticeType": 1}
    first = cde_lists.breakthrough_row({**base, "applyDate": "2026-08-01", "noticeDate": "2026-09-07"})
    second = cde_lists.breakthrough_row({**base, "applyDate": "2026-07-27", "noticeDate": "2026-08-24"})
    assert first[0] != second[0]


def test_notice_and_inclusion_of_one_application_are_the_same_record():
    base = {"acceptid": "CXSL2200455", "drgnamecn": "注射用YL202", "company": "宜联", "applyDate": "2026-10-21"}
    notice = cde_lists.breakthrough_row({**base, "noticeType": 0})
    included = cde_lists.breakthrough_row({**base, "noticeType": 1})
    assert notice[0] == included[0]
    assert (notice[3]["公示阶段"], included[3]["公示阶段"]) == ("拟纳入（公示中）", "已纳入")


def test_data_protection_row_one_record_per_approval_number():
    row = {"acceptid": "JXHS2600037", "drgnamecn": "塞匹蝶呤颗粒", "holder": "PTC", "pzwh": "国药准字HJ20260105",
           "pzdate": "2026年11月18日", "sjbhQx": "6年", "remarks": None}
    key, _, date, fields = cde_lists.data_protection_row(row)
    assert key == "JXHS2600037|国药准字HJ20260105" and date == "2026-11-18"
    assert fields["备注"] == ""


def test_conditional_row_lists_each_indication_with_its_state():
    row = {"ypmc": "阿伐替尼片", "ssxkcyr": "Blueprint Medicines Corporation", "list": [
        {"instruction": "GIST。", "bcftjpzDate": "2021-03-30", "state": "已常规批准"},
        {"instruction": "SM。", "bcftjpzDate": "2023-01-10", "state": "研究进行中", "ypzczsyxq": "2028-01-09"}]}
    key, _, date, fields = cde_lists.conditional_row(row)
    assert key == "阿伐替尼片|Blueprint Medicines Corporation" and date == "2023-01-10"
    assert fields["适应症1"] == "GIST。（批准日期 2021-03-30，状态 已常规批准）"
    assert fields["适应症2"] == "SM。（批准日期 2023-01-10，状态 研究进行中，注册证有效期至 2028-01-09）"


def test_record_identity_ignores_the_tab_marker():
    profile = SITE_PROFILES["cde_gs"]
    url = "https://www.cde.org.cn/main/xxgk/listpage/da6efd086c099b7fc949121166f0130c"
    row = {"acceptid": "CXSL2200455", "drgnamecn": "注射用YL202", "applyDate": "2026-10-21", "noticeType": 0}
    notice = JsonListDriver("cde_gs", profile, url + "#拟公示")._record(row)
    included = JsonListDriver("cde_gs", profile, url)._record({**row, "noticeType": 1})
    assert notice["uuid"] == included["uuid"] and notice["parse_method"] == "json_row"


def test_every_entry_has_a_list_spec():
    for site in ("cde_xxgk", "cde_gs", "cde_ftjpz"):
        profile = SITE_PROFILES[site]
        assert set(profile["start_urls"]) == set(profile["json_lists"])


def test_normalized_companies_class_and_misplaced_type():
    got = cde_lists.normalized({"企业名称": "Sanofi Winthrop Industrie;SANOFI WINTHROP INDUSTRIE；SANOFI S.r.l.;/;",
                                "注册分类": "化学药品5.1类"})
    assert got == {"companies": ["Sanofi Winthrop Industrie", "SANOFI S.r.l."], "registration_class": "5.1"}
    assert cde_lists.normalized({"上市许可持有人": "— — — —;PTC"})["companies"] == ["PTC"]
    assert cde_lists.normalized({"注册分类": "4类"})["registration_class"] == "4"
    assert cde_lists.normalized({"药品类型": "", "申请类型": "生物制品"})["warnings"] == [
        "药品类型为空", "申请类型里写的是药品类型：生物制品"]


# ── M38 行不丢、字段补齐 ────────────────────────────────────────────────────────────────


def _driver(site="cde_gs", url="https://www.cde.org.cn/main/xxgk/listpage/da6efd086c099b7fc949121166f0130c"):
    return JsonListDriver(site, SITE_PROFILES[site], url)


def test_breakthrough_rows_of_one_accept_no_and_apply_date_each_make_a_record():
    """百利 BL-B01D1（CXSL2101249）站上 8 行，申请日期相同：行内部编号让每一行各是一条记录。"""
    base = {"acceptid": "CXSL2101249", "drgnamecn": "注射用BL-B01D1", "applyDate": "2024-08-09", "noticeType": 1,
            "noticeDate": "2024-09-23", "acceptidCODE": "2c85"}
    rows = [{**base, "bcaidCODE": f"a{n}", "bcnidCODE": f"n{n}"} for n in range(8)]
    keys = [cde_lists.breakthrough_row(row)[0] for row in rows]
    assert len(set(keys)) == 8 and keys[0] == "CXSL2101249|2024-08-09|n0"
    driver = _driver()
    assert len({driver._record(row)["uuid"] for row in rows}) == 8 and driver.dup_rows == 0


def test_priority_rows_of_one_accept_no_and_apply_date_each_make_a_record():
    base = {"acceptid": "CYHS1900190", "drgnamecn": "注射用盐酸苯达莫司汀", "applyDate": "2019-04-18", "noticeType": 2}
    first = cde_lists.priority_row({**base, "pridCODE": "p1", "paidCODE": "a1"})
    second = cde_lists.priority_row({**base, "pridCODE": "p2", "paidCODE": "a2"})
    assert first[0] != second[0] and first[0] == "CYHS1900190|2019-04-18|p1"


def test_notice_to_inclusion_with_the_same_row_code_is_one_identity():
    """拟公示→纳入：行内部编号不变，身份不变（同一条记录的新版本）；公示日期、阶段变了不影响身份。"""
    row = {"acceptid": "CXSL2200455", "drgnamecn": "注射用YL202", "applyDate": "2026-10-21",
           "bcaidCODE": "91d8", "bcnidCODE": "5290", "acceptidCODE": "7a9f", "noticeDate": "2026-11-23"}
    notice = cde_lists.breakthrough_row({**row, "noticeType": 0})
    included = cde_lists.breakthrough_row({**row, "noticeType": 1, "noticeDate": "2026-12-01"})
    assert notice[0] == included[0] == "CXSL2200455|2026-10-21|5290"
    priority = {"acceptid": "无", "drgnamecn": "玛巴洛沙韦干混悬剂", "applyDate": "2026-09-03", "pridCODE": "a02a"}
    assert cde_lists.priority_row({**priority, "noticeType": 1})[0] == \
        cde_lists.priority_row({**priority, "noticeType": 2})[0] == "pridCODE:a02a|2026-09-03"
    driver = _driver()
    assert driver._record({**row, "noticeType": 0})["uuid"] == driver._record({**row, "noticeType": 1})["uuid"]


def test_notice_stage_known_codes_map_to_the_page_words():
    assert cde_lists.breakthrough_row({"acceptid": "CXSL1", "noticeType": 0})[3]["公示阶段"] == "拟纳入（公示中）"
    assert cde_lists.breakthrough_row({"acceptid": "CXSL1", "noticeType": 1})[3]["公示阶段"] == "已纳入"
    assert cde_lists.priority_row({"acceptid": "CYHS1", "noticeType": 1})[3]["公示阶段"] == "拟纳入（公示中）"
    assert cde_lists.priority_row({"acceptid": "CYHS1", "noticeType": 2})[3]["公示阶段"] == "已纳入"


def test_notice_stage_unseen_code_is_written_as_unknown_code_not_a_bare_number():
    assert cde_lists.priority_row({"acceptid": "CYHS1", "noticeType": 9})[3]["公示阶段"] == "未知代码:9"
    assert cde_lists.breakthrough_row({"acceptid": "CXSL1", "noticeType": 3})[3]["公示阶段"] == "未知代码:3"
    assert cde_lists.priority_row({"acceptid": "CYHS1"})[3]["公示阶段"] == ""  # 没有代码不是“没见过的代码”


def test_notice_stage_priority_code_3_goes_through_the_constant():
    got = cde_lists.priority_row({"acceptid": "CYHS1900190", "noticeType": 3})[3]["公示阶段"]
    assert got == cde_lists.PRIORITY_STAGE_3 == "终止程序"  # 页面脚本模板里 noticeType 3 显示的字
    assert not got.isdigit() and not got.startswith("未知代码")
    assert cde_lists.priority_row({"acceptid": "CYHS1", "noticeType": 0})[3]["公示阶段"] == "作废"  # 同一模板里 0 显示的字


_ACCEPTANCE_URL = "https://www.cde.org.cn/main/xxgk/listpage/9f9c74c73e0f8f56a8bfbc646055026d"


def test_dup_rows_two_identical_rows_make_one_record_and_are_counted():
    """受理品种里同一受理号列了两遍、各栏完全相同（CXSS2600014）：并成一条，第二行是 DupRow（占一个位置、不出记录）；
    计数和受理号由读取方读到这一行时记进回执（M39-R7：不再是驱动翻出这一页时就记，tests/test_dup_across_segments.py 验计数）。"""
    row = {"companys": "某药业", "createdate": "2026-02-03", "acceptidCODE": "e514", "acceptid": "CXSS2600014",
           "drgnamecn": "某片", "drugtype": "化药", "applytype": "新药", "ROW_ID": 1}
    driver = _driver("cde_xxgk", _ACCEPTANCE_URL)
    first, second = driver._record(row), driver._record({**row, "ROW_ID": 2})
    assert first is not None and second == DupRow("CXSS2600014")


def test_dup_rows_same_accept_no_with_different_content_is_not_merged_or_counted():
    row = {"companys": "某药业", "createdate": "2026-02-03", "acceptid": "CXSS2600014", "drgnamecn": "某片"}
    driver = _driver("cde_xxgk", _ACCEPTANCE_URL)
    assert driver._record(row) is not None and driver._record({**row, "companys": "另一家"}) is not None
    assert (driver.dup_rows, driver.dup_ids) == (0, [])


def test_dup_rows_go_into_the_read_result_and_the_receipt():
    from types import SimpleNamespace

    from fetch import site_crawler
    from store import records

    driver = _driver()
    driver.dup_rows, driver.dup_ids = 2, ["CXSS2600014", "CXSS2600015"]
    reader = SimpleNamespace(records=[], driver=driver, rows_listed=None, anchor_lost=False, coverage=[], unread=[],
                             skipped=[], group=0)
    got = site_crawler._site_read_result(None, reader, True, "upstream_exhausted", None, None)
    assert got["dup_rows"] == 2 and got["dup_ids"] == ["CXSS2600014", "CXSS2600015"]
    assert "dup_rows" in records.RECEIPT_COUNTS and "dup_ids" in records.REPORTED
    reader.driver = None  # 别的读法没有这两项
    assert "dup_rows" not in site_crawler._site_read_result(None, reader, True, "upstream_exhausted", None, None)


def test_accept_year_from_the_accept_no_and_its_source_are_written():
    row = {"acceptid": "CXHL2601182", "drgnamecn": "某胶囊", "companys": "某药业", "lcmsxkRegisterkind": "化学药品1类"}
    _, _, date, fields = cde_lists.implied_license_row(row)
    got = cde_lists.implied_license_extra(fields)
    assert got["accept_year"] == 2026 and got["accept_year_from"] == "accept_no" and got["registration_class"] == "1"
    assert cde_lists.implied_license_extra({"受理号": "CYHL1100005"})["accept_year"] == 2011
    assert date == ""  # 名单不给日期，不拿受理年份当许可日期


def test_accept_year_not_written_for_irregular_accept_no_or_a_year_out_of_range():
    for accept in ("", "无", "CXHL26011", "XXXX2601182", "CXHL1001182", "CXHL9901182", "cxhl2601182"):
        got = cde_lists.implied_license_extra({"受理号": accept})
        assert "accept_year" not in got and "accept_year_from" not in got, accept
