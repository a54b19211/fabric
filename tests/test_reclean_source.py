"""ops/reclean_source.py 不连库的部分：联系人行的数法、没有显式库名不许 --apply、参数。"""

import pytest

from ops import reclean_source

PAGE = ("# 某试验\n\n**登记号**: CTR20240001\n\n**申请人联系人**: 测试联系人\n\n**联系人姓名**: 测试联系人\n\n"
        "**联系人Email**: test@example.invalid\n\n**试验目的**: 评价安全性\n")


def test_contact_lines_are_counted_by_the_cleaning_rule_itself():
    assert reclean_source.contact_lines("cde_ctr", PAGE) == 3
    assert reclean_source.contact_lines("cde_ctr", "**试验目的**: 评价安全性") == 0
    assert reclean_source.contact_lines("nmpa", PAGE) == 0  # 没登记规则的来源不数
    assert reclean_source.contact_lines("cde_ctr", None) == 0


def test_the_current_rule_removes_every_counted_line():
    from clean import clean_text

    body = clean_text.clean_markdown(PAGE, source_id="cde_ctr")["text"]
    assert reclean_source.contact_lines("cde_ctr", body) == 0 and "CTR20240001" in body


def test_apply_needs_an_explicit_database(monkeypatch):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    with pytest.raises(SystemExit):
        reclean_source.main(["cde_ctr", "--before", "2026-12-01 13:42:12+00", "--apply"])


def test_dry_run_and_apply_cannot_be_combined():
    with pytest.raises(SystemExit):
        reclean_source.main(["cde_ctr", "--before", "2026-12-01", "--apply", "--dry-run"])


def test_emails_and_phones_are_counted_as_versions_not_values():
    assert reclean_source.contact_values("cde_ctr", "**职称**: 医师 test@example.invalid") == (1, 0)
    assert reclean_source.contact_values("cde_ctr", "联系 13800000000 与 010-00000000") == (0, 1)
    assert reclean_source.contact_values("cde_ctr", "CTR20240001 2024-05-01 2024-0123") == (0, 0)
    assert reclean_source.contact_values("pubmed", "test@example.invalid") == (0, 0)  # 名单外的来源不数
    assert reclean_source.contact_values("nmpa", "test@example.invalid") == (1, 0)  # 去值名单内的来源也数（T1-01）
