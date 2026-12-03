"""FDA 警告信：列表行、信的网页解析、清洗去联系人、同一限速组取最严的间隔。样例里的人名、邮箱、电话都是编的。"""

from clean.clean_text import WARNING_LETTER_CONTACT_RULE, clean_markdown
from fetch import rate
from fetch.extractors.fda import warning_letters as wl

ROW = [
    '<time datetime="2026-12-01T05:00:00Z">12/01/2026</time>\n',
    '<time datetime="2026-11-19T05:00:00Z">11/19/2026</time>\n',
    '<a href="/inspections-compliance-enforcement-and-criminal-investigations/warning-letters/example-pharma-co-ltd-700001-11192026">'
    'Example Pharma Co., Ltd</a>',
    "Center for Drug Evaluation and Research (CDER)",
    "CGMP/Active Pharmaceutical Ingredient (API)/Adulterated",
    "", "", "",
]

PAGE = """<html><body><main><article id="main-content">
<h1 class="content-title">Example Pharma Co., Ltd <span>MARCS-CMS 700001 — <time datetime="2026-11-19T00:00:00Z">November 19, 2026</time></span></h1>
<div class="col-md-8"><dl class="lcds-description-list--grid"><dt>Delivery Method:</dt><dd>VIA EMAIL</dd>
<dt>Reference #:</dt><dd>320-27-99</dd><dt>Product:</dt><dd>Drugs</dd></dl><hr>
<div class="row inset-column"><div><dl><dt>Recipient:</dt>
<dd><div class="field field--name-field-recipient-name"><div class="field--label">Recipient Name</div><div class="field--item">Alex Sample</div></div></dd>
<dd><div class="field field--name-field-recipient-title"><div class="field--label">Recipient Title</div><div class="field--item">General Manager</div></div></dd>
<dd>Example Pharma Co., Ltd</dd>
<dd><p class="address"><span class="address-line1">No. 1 Example Rd.</span><br><span class="locality">Example City</span><br><span class="country">China</span></p></dd>
<dd><a href="mailto:x@example.com">x@example.com</a></dd></dl></div>
<div><dl><dt>Issuing Office:</dt><dd>Center for Drug Evaluation and Research (CDER)</dd><dd><p class="address"><span class="country">United States</span></p></dd></dl></div></div>
<hr>
<p>November 19, 2026</p><p>Dear Mr. Sample:</p>
<p>This warning letter summarizes significant deviations at your facility (FEI 3000000001).</p>
<p>Send your response to example-office@fda.hhs.gov or call 301-555-0100. Identify it with ATTN: Robin Placeholder in the subject line.</p>
<p>If you have questions, please contact: Jordan Fakename at the office above, or contact the FDA Industry Systems help desk.</p>
<p>Sincerely,<br>/S/</p><p>Pat Example<br>Director<br>Office of Manufacturing Quality</p><p>cc: Someone Else</p>
<p>Unrelated closing paragraph that should stay.</p>
</div></article></main></body></html>"""


def test_row_and_letter():
    row = wl.parse_row(ROW)
    assert row["url"].startswith("https://www.fda.gov/inspections-compliance")
    assert (row["posted_date"], row["letter_issue_date"]) == ("2026-12-01", "2026-11-19")
    rec = wl.parse_letter(PAGE, row)
    extra = rec["extra"]
    assert extra["marcs_cms"] == "700001" and extra["reference_number"] == "320-27-99"
    assert extra["company_country"] == "China" and "No. 1 Example Rd." in extra["company_address"]
    assert extra["fei_numbers"] == ["3000000001"]
    assert "Alex Sample" not in rec["markdown"] and "General Manager" not in rec["markdown"]  # 收信人不取
    assert "x@example.com" not in rec["markdown"]
    assert rec["markdown"].startswith("# Example Pharma Co., Ltd — FDA Warning Letter MARCS-CMS 700001")
    assert rec["source_url"] == row["url"]


def test_clean_drops_contacts():
    rec = wl.parse_letter(PAGE, wl.parse_row(ROW))
    out = clean_markdown(rec["markdown"], source_id="fda_warning_letters")
    text = out["text"]
    for gone in ("Mr. Sample", "example-office@", "301-555-0100", "Robin Placeholder", "Pat Example", "Someone Else",
                 "Sincerely", "Jordan Fakename"):
        assert gone not in text, gone
    for kept in ("FEI 3000000001", "significant deviations", "Unrelated closing paragraph", "320-27-99", "FDA Industry Systems",
                 "Example Pharma Co., Ltd"):
        assert kept in text, kept
    assert "excluded_by_rule:" + WARNING_LETTER_CONTACT_RULE in out["warnings"]


def test_other_sources_untouched():
    text = "# T\n\nDear Mr. Sample:\n\nCall 301-555-0100.\n"
    assert "Mr. Sample" in clean_markdown(text, source_id="ema")["text"]


def test_a_record_over_the_size_limit_is_unread_not_a_failed_run():
    from fetch import site_crawler as sc
    from store.record_models import MAX_RECORD_BYTES

    big = {"uuid": "u1", "markdown": "x" * (MAX_RECORD_BYTES // 2 + 10), "source_url": "https://api.fda.gov/x"}
    assert sc._too_big(big, {"spl": "y" * (MAX_RECORD_BYTES // 2 + 10)})
    assert not sc._too_big({"markdown": "short"}, {"a": 1})


def test_only_the_label_source_gets_a_larger_record_limit():
    import pytest
    from pydantic import ValidationError

    from fetch import site_crawler as sc
    from store.record_models import MAX_RECORD_BYTES, ArchiveRecord, record_limit

    assert record_limit("fda_api_drug_label") == 10 * 1024 * 1024
    assert record_limit("fda_press") == record_limit(None) == MAX_RECORD_BYTES
    two_mb = {"text": "z" * (2 * 1024 * 1024)}
    assert sc._record("r1", two_mb, limit=record_limit("fda_api_drug_label")).source_record_id == "r1"
    with pytest.raises(ValidationError):
        sc._record("r1", two_mb, limit=record_limit("fda_press"))
    with pytest.raises(ValidationError):  # 不带上下文直接建：还是 1 MB
        ArchiveRecord(source_record_id="r1", record_kind="document", raw_content="z" * (MAX_RECORD_BYTES + 1))


def test_every_request_waits_for_the_30_second_gate(monkeypatch):
    waits, got = [], []
    monkeypatch.setattr(rate, "wait", lambda group, seconds, spread=0.0: waits.append((group, seconds)))

    class Resp:
        status_code, text = 200, PAGE

    monkeypatch.setattr(wl.transport, "get", lambda url, *a, **k: got.append(url) or Resp())
    wl._read_letter(wl.parse_row(ROW))
    assert waits == [("fda_warning_letters", 30.0)] and len(got) == 1
    assert rate.group_for_url(got[0]).rate_group == "fda.gov"  # 和别的 fda.gov 来源同一个门排队
