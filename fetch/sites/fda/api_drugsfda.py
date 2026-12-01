"""openFDA Drugs@FDA（药品批准记录）API 站点配置（M62）：一个申请号一条，products 和 submissions（提交和批准历史）原样存在原件里。"""
from fetch.extractors.fda._openfda_base import iter_openfda

SITE_KEY = "fda_api_drugsfda"

CONFIG = {
    "name": "FDA Drugs@FDA (openFDA API)",
    "source_type": "api",
    "url_pattern": "api.fda.gov/drug/drugsfda",
    "api": {
        "base_url": "https://api.fda.gov/drug/drugsfda.json",
        "endpoint": "/drug/drugsfda.json",
        "search": "",
        # 2026-12-01 总数 29,491，超过 skip 翻页的 25,000 上限，必须用 sort 走 search_after；申请号每条都有、且不重复。
        "sort": "application_number:asc",
        "max_records": 0,
    },
    "api_fetcher": iter_openfda,
    "api_resume": "link",
    "uid_field": "application_number",
    "field_map": {
        "title": ["products.0.brand_name", "openfda.brand_name.0", "application_number"],
        "publish_date": "submissions.0.submission_status_date",
        "summary": "products.0.active_ingredients.0.name",
        "drug_name": ["products.0.brand_name", "openfda.brand_name.0"],
        "manufacturer": "sponsor_name",
        "category": "__const__:药品批准记录",
        "source_url": "__const__:",
    },
    "extra_fields": {
        "application_number": "application_number",
        "sponsor_name": "sponsor_name",
        "active_ingredients": {"path": "products.0.active_ingredients", "type": "list", "key": "name"},
        "marketing_status": "products.0.marketing_status",
    },
}
