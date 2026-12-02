"""巨潮标题预筛（fetch/sites/cninfo_titles.py）和按名单补采的名单处理（ops/cninfo_by_list.py）。不联网、不连库。
标题取自 12 家已存公告里的真标题。"""

import json

import pytest

from fetch import listed
from fetch.site_profiles import SITE_PROFILES
from fetch.sites import cninfo, cninfo_titles
from ops import cninfo_by_list

SUBSTANCE = [
    "关于子公司马立巴韦片获得药品注册证书的公告",
    "关于获得创新药HSK47977片《药物临床试验批准通知书》的公告",
    "关于子公司A400(EP0031)新药上市申请获国家药品监督管理局受理的公告",
    "关于与AbbVie签署Nav1.8抑制剂授权许可协议的公告",
    "关于拟收购越南IMP公司股权的公告",
    "2025年年度报告",
    "2026年三季度报告",
    "2024年度业绩预告",
    "关于苯磺酸克利加巴林胶囊和考格列汀片被纳入国家医保目录的公告",
    "关于公司参与第十二批全国药品集中采购拟中选的公告",
    "关于司美格鲁肽注射液注册上市许可申请获受理的提示性公告",
    "关于子公司GenSci128片获得美国食品药品监督管理局孤儿药资格认定的公告",
    "北京双鹭药业股份有限公司关于仲裁案件进展暨就仲裁裁决申请中止执行并提供担保的公告",
    "关于子公司召回重酒石酸卡巴拉汀胶囊的公告",
]
PROCEDURAL = [
    "第十一届董事会第二十三次会议决议公告",
    "H股公告：翌日披露报表-回购股份",
    "独立董事2025年度述职报告（黄简）",
    "北京大成（长春）律师事务所关于长春高新技术产业（集团）股份有限公司2024年第四次临时股东大会的法律意见书",
    "关于使用自有闲置资金投资理财产品的公告",
    "关于为子公司提供担保的进展公告",
    "2024年年度报告摘要",
    "2025年半年度报告（英文版）",
    "关于召开2024年年度报告网上业绩说明会的公告",
    "关于控股股东部分股份质押及解除质押的公告",
    "财务管理制度（2025年12月）",
    "关于续聘公司2024年度会计师事务所的公告",
    "关于签订募集资金三方监管协议的公告",
]


@pytest.mark.parametrize("title", SUBSTANCE)
def test_substance_titles_are_parsed(title):
    assert cninfo_titles.screen(title)[0] == cninfo_titles.SUBSTANCE_KIND


@pytest.mark.parametrize("title", PROCEDURAL)
def test_procedural_titles_are_skipped(title):
    kind, word = cninfo_titles.screen(title)
    assert kind == cninfo_titles.PROCEDURAL_KIND and word and word in title


def test_a_title_no_list_knows_is_parsed_not_dropped():
    assert cninfo_titles.screen("恒瑞医药公告") == (cninfo_titles.SUBSTANCE_KIND, "")


def _row(title):
    return {"secCode": "600276", "secName": "恒瑞医药", "announcementId": "1001", "announcementTitle": title,
            "announcementTime": 1796054400000, "adjunctUrl": "finalpage/2026-12-01/1001.PDF"}


COMPANY = {"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE"}


def test_a_procedural_announcement_keeps_its_pdf_address_but_has_no_attachment():
    api = SITE_PROFILES["cninfo"]["api"]
    row = cninfo._parse_row(_row("第五届董事会第四十五次会议决议公告"), COMPANY, api)
    assert row["attachment_links"] == [] and row["pdf_url"].endswith("1001.PDF")
    assert row["title_screen"] == "procedural" and row["title_screen_word"] == "决议公告"


def test_a_substance_announcement_is_exactly_as_before_the_screen():
    api = SITE_PROFILES["cninfo"]["api"]
    row = cninfo._parse_row(_row("关于获得药品注册证书的公告"), COMPANY, api)
    assert row["attachment_links"] == [{"url": row["pdf_url"], "name": "1001.PDF"}]
    assert "title_screen" not in row and "title_screen_word" not in row  # 记录不加栏：已存的实质公告重读不出新版本


def test_the_screen_can_be_switched_off():
    api = {**SITE_PROFILES["cninfo"]["api"], "screen_titles": False}
    row = cninfo._parse_row(_row("第五届董事会第四十五次会议决议公告"), COMPANY, api)
    assert row["attachment_links"] and "title_screen" not in row


def test_names_file_codes_names_comments_and_duplicates(tmp_path, monkeypatch):
    names = tmp_path / "list.txt"
    names.write_text("# 重点企业\n600276 恒瑞医药\n000661,长春高新\n长春高新\n丽珠集团\n920047 北交所的\n不认识的公司\n600276\n",
                     encoding="utf-8")
    table = tmp_path / "listed.json"
    table.write_text(json.dumps({"version": "t", "cninfo": [{"code": "000513", "name_cn": "丽珠集团", "exchange": "SZSE"}]}),
                     encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(table))
    monkeypatch.setattr(cninfo_by_list, "atlas_orgs", lambda: [
        {"name_cn": "江苏恒瑞医药股份有限公司", "aliases": ["恒瑞医药"], "exchange": "SSE", "code": "600276", "cninfo_org_id": "gssh0600276"}])
    rows = cninfo_by_list.read_names(names)
    assert rows == [("600276", "恒瑞医药"), ("000661", "长春高新"), ("", "长春高新"), ("", "丽珠集团"), ("920047", "北交所的"),
                    ("", "不认识的公司")]
    companies, unresolved = cninfo_by_list.resolve(rows)
    assert [(c["code"], c["exchange"]) for c in companies] == [("600276", "SSE"), ("000661", "SZSE"), ("000513", "SZSE")]
    assert companies[0]["cninfo_org_id"] == "gssh0600276"  # Atlas 名单里有机构编号就带上，读的时候不用再查股票清单
    assert cninfo_by_list.resolve([("", "江苏恒瑞医药股份有限公司")])[0][0]["code"] == "600276"  # 全称也认
    assert [u["line"] for u in unresolved] == ["长春高新", "920047 北交所的", "不认识的公司"]  # 名称只认现行清单里的，不猜


def test_batches_and_done_companies():
    companies = [{"code": f"60000{i}", "name_cn": "", "exchange": "SSE"} for i in range(5)]
    assert [c["code"] for c in cninfo_by_list.pick(companies, 2, 2)] == ["600002", "600003"]
    assert cninfo_by_list.pick(companies, 0, 1) == companies
    counts = {"600000": {"stored": 10, "site_total": 10}, "600001": {"stored": 3, "site_total": 10},
              "600002": {"stored": 0, "site_total": None}}
    todo, done = cninfo_by_list.plan_rows(companies[:3], counts, include_done=False)
    assert [c["code"] for c in todo] == ["600001", "600002"] and [c["code"] for c in done] == ["600000"]
    todo, done = cninfo_by_list.plan_rows(companies[:3], counts, include_done=True)
    assert len(todo) == 3 and not done


def test_the_list_file_is_the_collector_format_and_its_name_is_its_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(cninfo_by_list, "WORK_DIR", tmp_path)
    path, digest = cninfo_by_list.list_file([{"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE", "stored": 0}])
    monkeypatch.setenv(listed.ENV, str(path))
    assert digest in path.name and [c["code"] for c in listed.cninfo_companies()] == ["600276"]
    assert cninfo_by_list.list_file([{"code": "600276", "name_cn": "恒瑞医药", "exchange": "SSE"}])[1] == digest


def test_a_segment_that_would_run_past_seven_is_not_started():
    from datetime import datetime, timezone

    utc = timezone.utc
    assert cninfo_by_list.leg_fits(datetime(2026, 12, 3, 14, 10, tzinfo=utc), 120)  # 北京 22:10
    assert cninfo_by_list.leg_fits(datetime(2026, 12, 3, 22, 50, tzinfo=utc), 120)  # 北京 06:50
    assert not cninfo_by_list.leg_fits(datetime(2026, 12, 3, 22, 57, tzinfo=utc), 120)  # 北京 06:57：读满就过 07:00
    assert not cninfo_by_list.leg_fits(datetime(2026, 12, 3, 13, 59, tzinfo=utc), 120)  # 北京 21:59


def test_the_nightly_script_without_a_list_just_says_it_waits(tmp_path):
    import os
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "ops" / "cninfo_by_list_nightly.sh"
    env = {**os.environ, "CNINFO_BY_LIST_FILE": str(tmp_path / "none.txt"), "CNINFO_BY_LIST_LOG_DIR": str(tmp_path / "logs")}
    done = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and done.stdout.startswith("等名单") and not (tmp_path / "logs").exists()
