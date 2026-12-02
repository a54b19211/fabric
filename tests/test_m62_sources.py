"""M62 / M63：美国药监局批准记录、橙皮书和 EMA 药品总表的读取（不发请求，用假的整份文件和接口应答）。"""
import io
import json
import zipfile

import httpx
import pytest

from fetch import catalog, transport
from fetch.api_fields import to_result
from fetch.extractors import bulk_file
from fetch.site_profiles import SITE_PROFILES
from store.record_models import FabricError

NEW = ("fda_api_drugsfda", "fda_api_orangebook", "fda_drugsfda_files", "fda_orangebook_files", "ema_medicines")


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text.encode("cp1252"))
    return buf.getvalue()


def _response(content: bytes, status=200):
    return httpx.Response(status, content=content, request=httpx.Request("GET", "https://x.test/"))


@pytest.fixture(autouse=True)
def _no_cache():
    bulk_file._CACHE.clear()
    yield
    bulk_file._CACHE.clear()


def test_new_sources_are_registered_active_and_scheduled():
    for source in NEW:
        assert source in catalog.FETCHABLE and source in SITE_PROFILES
        assert catalog.spec(source).evidence_types == ("regulatory_approval",)
        assert catalog.spec(source).incremental.kind == "full_reread"
    assert {w["request"]["source_id"] for w in catalog.WATCHES} >= set(NEW)
    assert "purple_book" in {g["source_id"] for g in catalog.gaps()}  # 入口没找到，缺口里写明


def test_openfda_sources_use_deep_paging_because_totals_pass_the_skip_limit():
    # 接口总数 29,491 和 48,990 都超过 skip 翻页的 25,000 上限
    for source in ("fda_api_drugsfda", "fda_api_orangebook"):
        assert SITE_PROFILES[source]["api"]["sort"] and SITE_PROFILES[source]["api_resume"] == "link"


def test_orangebook_api_record_key_is_type_number_and_product(monkeypatch):
    raw = {"approval_date": "20001201", "product_number": "002", "products": [{
        "application_type": "A", "application_number": "065055", "brand_name": "DOXYCYCLINE",
        "application_full_name": "STRIDES PHARMA", "active_ingredients": [{"name": "DOXYCYCLINE", "strength": "100MG"}],
        "therapeutic_equivalence_codes": ["AB"], "marketing_status": "HUMAN PRESCRIPTION DRUG"}]}
    profile = SITE_PROFILES["fda_api_orangebook"]
    from fetch.sites.fda import api_orangebook

    monkeypatch.setattr(api_orangebook, "iter_openfda", lambda cfg: iter([raw]))
    row = next(api_orangebook.iter_orangebook({}))
    parsed, kept = to_result("fda_api_orangebook", profile, row)
    assert row["record_key"] == "A065055-002" and kept["product_number"] == "002"
    assert parsed["title"] == "DOXYCYCLINE" and parsed["publish_date"] == "2000-12-01"
    assert parsed["extra"]["te_codes"] == ["AB"] and parsed["structured_data"]["manufacturer"] == "STRIDES PHARMA"


def test_drugsfda_api_record_keeps_products_and_submission_history():
    raw = {"application_number": "NDA021234", "sponsor_name": "ACME", "openfda": {},
           "products": [{"brand_name": "ZED", "active_ingredients": [{"name": "ZEDINE"}], "marketing_status": "Prescription"}],
           "submissions": [{"submission_type": "ORIG", "submission_status_date": "20050102"},
                           {"submission_type": "SUPPL", "submission_status_date": "20100304"}]}
    parsed, kept = to_result("fda_api_drugsfda", SITE_PROFILES["fda_api_drugsfda"], raw)
    assert parsed["title"] == "ZED" and parsed["publish_date"] == "2005-01-02"
    assert len(kept["submissions"]) == 2 and parsed["extra"]["application_number"] == "NDA021234"


DRUGSFDA = {
    "Applications.txt": "ApplNo\tApplType\tApplPublicNotes\tSponsorName\n000004\tNDA\t\tPHARMICS\n761530\tBLA\t\tVIRIDIAN\n",
    "Products.txt": "ApplNo\tProductNo\tForm\tStrength\tReferenceDrug\tDrugName\tActiveIngredient\tReferenceStandard\n"
                    "761530\t001\tINJECTION\t500MG\t0\tLUMVOA\tVELIGROTUG\t0\n000004\t004\tDROPS\t1%\t0\tPAREDRINE\tHYDROXY\t0\n",
    "Submissions.txt": "ApplNo\tSubmissionClassCodeID\tSubmissionType\tSubmissionNo\tSubmissionStatus\tSubmissionStatusDate\n"
                       "000004\t19\tORIG\t1\tAP\t1969-07-16 00:00:00\n761530\t7\tORIG\t1\tAP\t2026-06-26 00:00:00\n",
    "ApplicationDocs.txt": "ApplicationDocsID\tApplicationDocsTypeID\tApplNo\tSubmissionType\tSubmissionNo\tApplicationDocsTitle\t"
                           "ApplicationDocsURL\tApplicationDocsDate\n1\t2\t761530\tORIG\t1\t0\thttps://www.accessdata.fda.gov/x/761530ltr.pdf\t2026-07-10 00:00:00\n",
    "ApplicationsDocsType_Lookup.txt": "ApplicationDocsType_Lookup_ID\tApplicationDocsType_Lookup_Description\n2\tLetter\n",
}


def test_drugsfda_file_one_record_per_application_with_letter_urls(monkeypatch):
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(_zip(DRUGSFDA)))
    profile = SITE_PROFILES["fda_drugsfda_files"]
    rows = list(profile["api_fetcher"](profile["api"]))
    assert [r["extra"]["appl_no"] for r in rows] == ["000004", "761530"]
    bla = rows[1]
    assert bla["extra"]["documents"][0]["url"].endswith("761530ltr.pdf") and bla["extra"]["documents"][0]["type"] == "Letter"
    assert bla["publish_date"] == "2026-07-10" and rows[0]["publish_date"] == "1969-07-16"  # 没有文件的用最近一次提交日期
    assert len({r["uuid"] for r in rows}) == 2 and "LUMVOA" in bla["title"]


def test_whole_file_is_downloaded_once_for_all_segments(monkeypatch):
    calls = []
    monkeypatch.setattr(transport, "get", lambda *a, **k: calls.append(1) or _response(_zip(DRUGSFDA)))
    profile = SITE_PROFILES["fda_drugsfda_files"]
    for _ in range(3):  # 一次读取最多 100 条，分段读就是多次调用
        list(profile["api_fetcher"](profile["api"]))
    assert len(calls) == 1


def test_orangebook_file_joins_patents_and_exclusivity_to_products_and_keeps_orphans(monkeypatch):
    files = {
        "Products.txt": "Ingredient~DF;Route~Trade_Name~Applicant~Strength~Appl_Type~Appl_No~Product_No~TE_Code~Approval_Date~RLD~RS~Type~Applicant_Full_Name\n"
                        "ZEDINE~TABLET;ORAL~ZED~ACME~5MG~N~021234~001~~Jan 02, 2005~Yes~Yes~RX~ACME INC\n",
        "Patent.txt": "Appl_Type~Appl_No~Product_No~Patent_No~Patent_Expire_Date_Text~Drug_Substance_Flag~Drug_Product_Flag~Patent_Use_Code~Delist_Flag~Submission_Date\n"
                      "N~021234~001~9999999~Mar 04, 2031~Y~~U-1~~Jan 01, 2010\nN~099999~001~1111111~Mar 04, 2031~Y~~~~Jan 01, 2010\n",
        "exclusivity.txt": "Appl_Type~Appl_No~Product_No~Exclusivity_Code~Exclusivity_Date\nN~021234~001~NCE~Jan 02, 2030\n",
    }
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(_zip(files)))
    profile = SITE_PROFILES["fda_orangebook_files"]
    rows = {r["extra"]["record_key"]: r for r in profile["api_fetcher"](profile["api"])}
    assert set(rows) == {"N021234-001", "N099999-001"}
    main = rows["N021234-001"]["extra"]
    assert main["patent_count"] == 1 and main["exclusivities"][0]["Exclusivity_Code"] == "NCE"
    assert rows["N099999-001"]["extra"]["product"] == {} and rows["N099999-001"]["extra"]["patent_count"] == 1


def test_a_changed_file_format_fails_loudly_instead_of_reading_empty(monkeypatch):
    broken = {**DRUGSFDA, "Applications.txt": "Foo\tBar\n1\t2\n"}
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(_zip(broken)))
    profile = SITE_PROFILES["fda_drugsfda_files"]
    with pytest.raises(FabricError, match="缺列"):
        list(profile["api_fetcher"](profile["api"]))
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(b"not a zip"))
    bulk_file._CACHE.clear()
    with pytest.raises(FabricError, match="ZIP"):
        list(SITE_PROFILES["fda_orangebook_files"]["api_fetcher"](SITE_PROFILES["fda_orangebook_files"]["api"]))


EMA = {"meta": {"total_records": 3, "timestamp": "2026-12-01T06:17:12Z"}, "data": [
    {"category": "Human", "name_of_medicine": "Beta", "ema_product_number": "EMEA/H/C/000200", "orphan_medicine": "Yes",
     "conditional_approval": "No", "first_published_date": "", "european_commission_decision_date": "05/07/2000",
     "medicine_url": "https://www.ema.europa.eu/en/medicines/human/EPAR/beta"},
    {"category": "Veterinary", "name_of_medicine": "Alpha", "ema_product_number": "EMEA/V/C/000100", "first_published_date": "03/02/2020"},
    {"category": "Human", "name_of_medicine": "no key"}]}


def test_ema_medicines_one_record_per_product_number_human_and_veterinary_with_european_dates(monkeypatch):
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(json.dumps(EMA).encode()))
    profile = SITE_PROFILES["ema_medicines"]
    rows = list(profile["api_fetcher"](profile["api"]))
    assert [r["extra"]["ema_product_number"] for r in rows] == ["EMEA/H/C/000200", "EMEA/V/C/000100"]  # 按产品号排，没有产品号的不出
    assert [r["structured_data"]["category"] for r in rows] == ["Human", "Veterinary"]
    assert rows[0]["publish_date"] == "2000-07-05" and rows[1]["publish_date"] == "2020-02-03"  # 日/月/年，不是月/日/年
    assert rows[0]["extra"]["orphan_medicine"] == "Yes" and "file_timestamp" not in rows[0]["extra"]  # 文件级的栏不进记录


def test_ema_throttle_page_is_a_failed_read_not_an_empty_one(monkeypatch):
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(b"<html><title>Sorry - 2001899</title></html>"))
    profile = SITE_PROFILES["ema_medicines"]
    with pytest.raises(FabricError, match="限流页"):
        list(profile["api_fetcher"](profile["api"]))
    assert not bulk_file._CACHE  # 坏页不缓存


def test_ema_file_shorter_than_its_own_total_is_a_failed_read(monkeypatch):
    """12-02：拿到的文件只有 296 条、meta 写 2,765，不能当读到底。"""
    short = {"meta": {"total_records": 2765, "timestamp": "2026-12-01T18:01:54Z"}, "data": EMA["data"][:2]}
    monkeypatch.setattr(transport, "get", lambda *a, **k: _response(json.dumps(short).encode()))
    bulk_file._CACHE.clear()
    profile = SITE_PROFILES["ema_medicines"]
    with pytest.raises(FabricError, match="不完整"):
        list(profile["api_fetcher"](profile["api"]))
    assert not bulk_file._CACHE  # 不完整的文件不缓存，下一次重取
