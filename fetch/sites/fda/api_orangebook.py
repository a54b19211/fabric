"""openFDA 橙皮书（Orange Book）API 站点配置（M62）：一个产品（申请类型+申请号+产品号）一条。
接口里没有专利和独占期，那两样见 file_orangebook.py（整份文件）。"""
from fetch.extractors.fda._openfda_base import iter_openfda

SITE_KEY = "fda_api_orangebook"


def iter_orangebook(api_cfg):
    """照 openFDA 读，每条加一个 record_key：申请类型 + 申请号 + 产品号（同一个申请号下每个规格一条）。"""
    for raw in iter_openfda(api_cfg):
        product = (raw.get("products") or [{}])[0]
        raw["record_key"] = f"{product.get('application_type', '')}{product.get('application_number', '')}-{raw.get('product_number', '')}"
        yield raw


CONFIG = {
    "name": "FDA Orange Book (openFDA API)",
    "source_type": "api",
    "url_pattern": "api.fda.gov/drug/orangebook",
    "api": {
        "base_url": "https://api.fda.gov/drug/orangebook.json",
        "endpoint": "/drug/orangebook.json",
        "search": "",
        # 2026-12-01 总数 48,990，超过 skip 翻页的 25,000 上限，必须走 search_after
        "sort": "approval_date:desc",
        "max_records": 0,
    },
    "api_fetcher": iter_orangebook,
    "api_resume": "link",
    "uid_field": "record_key",
    "field_map": {
        "title": ["products.0.brand_name", "record_key"],
        "publish_date": "approval_date",
        "summary": "products.0.active_ingredients.0.name",
        "drug_name": "products.0.brand_name",
        "manufacturer": "products.0.application_full_name",
        "category": "__const__:橙皮书",
        "source_url": "__const__:",
    },
    "extra_fields": {
        "record_key": "record_key",
        "application_number": "products.0.application_number",
        "application_type": "products.0.application_type",
        "product_number": "product_number",
        "marketing_status": "products.0.marketing_status",
        "te_codes": {"path": "products.0.therapeutic_equivalence_codes", "type": "list"},
        "active_ingredients": {"path": "products.0.active_ingredients", "type": "list", "key": "name"},
    },
}
