"""CDE 信息公开列表数据的一行 → 记录（fetch/extractors/cde_lists.py）。行取自 2026-11-24 站上实际返回的数据。"""

from fetch.extractors import cde_lists
from fetch.json_list import JsonListDriver
from fetch.site_profiles import SITE_PROFILES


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
