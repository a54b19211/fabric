"""CDE 附件开头的说明（clean_stage.attachment_with_parent）和指导原则信息表的结构化字段（fetch/extractors/cde.py）。"""

from pathlib import Path

from scrapling.parser import Selector

from clean.clean_stage import attachment_with_parent
from fetch.extractors.cde import extract_cde_detail, guideline_fields
from fetch.site_crawler import _attachment_fields, _parent_context
from fetch.site_profiles import SITE_PROFILES

FIXTURE = Path(__file__).parent / "fixtures" / "site_pages" / "cde_zdyz_detail.html"


def test_guideline_detail_gives_scope_category_and_status():
    extra = extract_cde_detail(Selector(FIXTURE.read_text(encoding="utf-8")))["extra"]
    assert extra["scope"] == ["化学药", "中药", "生物制品"]
    assert extra["category"] == "临床" and extra["status"] == "颁布" and extra["status_norm"] == "现行"
    assert extra["attachment_about"] == ["适用范围：化学药、中药、生物制品", "专业分类：临床", "版本状态：现行"]


def test_guideline_status_spellings_are_unified():
    assert guideline_fields([("版本状态", "已废止")])["status_norm"] == "废止"
    assert guideline_fields([("版本状态", "中心批准")])["status_norm"] == "现行"
    assert guideline_fields([("版本状态", "试行")])["status_norm"] == "试行"  # 没见过的写法原样
    assert guideline_fields([("适用范围", "化学药物，中药、\n生物制品")])["scope"] == ["化学药物", "中药", "生物制品"]


def test_guideline_attachment_opens_with_the_guideline_and_its_scope():
    parsed = {"title": "药物临床试验安全信息报告与风险沟通交流技术指导原则", "publish_date": "2026-11-09",
              "extra": guideline_fields([("适用范围", "化学药,中药"), ("专业分类", "临床"), ("版本状态", "颁布")])}
    parent = _parent_context(SITE_PROFILES["cde_zdyz"], parsed)
    facts, *_ = _attachment_fields({"parent": parent, "file_name": "指导原则.pdf"})
    text = attachment_with_parent("药物临床试验安全信息报告与风险沟通交流技术指导原则.pdf", facts, "## 一、概述\n\n正文。")
    assert text.split("\n", 1)[0] == (
        "# 药物临床试验安全信息报告与风险沟通交流技术指导原则（所属指导原则：药物临床试验安全信息报告与风险沟通交流技术指导原则，"
        "发布日期：2026-11-09，适用范围：化学药、中药，专业分类：临床，版本状态：现行）")


def test_nmpa_header_is_unchanged():
    facts = {"parent_title": "某公告", "parent_publish_date": "2026-11-11"}
    assert attachment_with_parent("附件1.docx", facts, "正文。").startswith("# ")
    assert "（所属公告：某公告，发布日期：2026-11-11）" in attachment_with_parent("附件1.docx", facts, "正文。")
