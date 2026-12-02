"""没有落盘原件、但有公开原件地址的版本：/versions/{id}/original 给出公开地址（跳转并写明），不报 404。不连库。"""
from types import SimpleNamespace

from api.routers import fabric as router


def test_fda_crl_original_points_to_openfda_download():
    record = SimpleNamespace(source_id="fda_crl", facts={"file_name": "CRL_BLA125842_20261120.pdf"}, source_url=None)
    assert router.public_original_url(record) == "https://download.open.fda.gov/crl/CRL_BLA125842_20261120.pdf"


def test_other_sources_fall_back_to_their_public_page_or_nothing():
    page = SimpleNamespace(source_id="nmpa", facts={}, source_url="https://www.nmpa.gov.cn/x.html")
    assert router.public_original_url(page) == "https://www.nmpa.gov.cn/x.html"
    assert router.public_original_url(SimpleNamespace(source_id="x", facts={}, source_url="")) is None


def test_original_route_redirects_when_nothing_is_stored(monkeypatch):
    record = SimpleNamespace(source_id="fda_crl", facts={"file_name": "a b.pdf"}, source_url=None)
    monkeypatch.setattr(router, "_read_version", lambda *a: record)
    response = router.original("0" * 64, "fda_crl", "r", False, "current", None)
    assert response.status_code == 307
    assert response.headers["location"] == "https://download.open.fda.gov/crl/a%20b.pdf"
