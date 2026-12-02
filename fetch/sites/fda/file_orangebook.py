"""橙皮书整份文件（M62）：每月一份 EOBZIP（约 1 MB，Products / Patent / Exclusivity 三个文本表，波浪号分隔）。
一个产品（申请类型+申请号+产品号）一条，带这个产品的专利和独占期；接口版（fda_api_orangebook）没有这两样。
入口页 https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files ；官方说明是公有领域资料。
facts.structured 的药名取产品表的 Trade_Name（商品名），企业取 Applicant_Full_Name（申请人全称；没有全称取简称 Applicant），
和接口版（api_orangebook.py 的 brand_name、application_full_name）同一口径。2026-12-02 起接口版停采，只留这一份。"""
from fetch.api_fields import record
from fetch.extractors.bulk_file import fetch_bytes, group_by, need_columns, read_zip_tables

SITE_KEY = "fda_orangebook_files"
URL = "https://www.fda.gov/media/76860/download?attachment"
LABEL = "橙皮书"
ID = ("Appl_Type", "Appl_No", "Product_No")


def _key(row):
    return "{}{}-{}".format(*(row.get(c, "") for c in ID))


def build_records(tables: dict):
    products, patents, exclusivity = (tables.get(n, []) for n in ("products", "patent", "exclusivity"))
    for name, table in (("Products", products), ("Patent", patents), ("exclusivity", exclusivity)):
        need_columns(table, ID, f"{LABEL} {name}.txt")
    by_product = {_key(row): row for row in products}
    patents_by, excl_by = group_by(patents, _key), group_by(exclusivity, _key)
    for key in sorted({*by_product, *patents_by, *excl_by}):  # 产品表里没有的专利、独占期也留着（原样）
        product = by_product.get(key, {})
        title = f"{product.get('Trade_Name', '')} {key}".strip()
        pats, excl = patents_by.get(key, []), excl_by.get(key, [])
        lines = [f"# {title}", "", f"**key**: {key}", f"**product**: {product}"]
        lines += [f"**patent**: {p}" for p in pats] + [f"**exclusivity**: {e}" for e in excl]
        yield record(SITE_KEY, key, title, product.get("Approval_Date", ""), "\n".join(lines), URL,
                     category="橙皮书专利独占期", summary=product.get("Ingredient", ""),
                     drug_name=product.get("Trade_Name", ""),
                     manufacturer=product.get("Applicant_Full_Name") or product.get("Applicant", ""),
                     extra={"record_key": key, "product": product, "patents": pats, "exclusivities": excl,
                            "patent_count": len(pats), "exclusivity_count": len(excl), "file": URL})


def iter_orangebook_files(api):
    yield from build_records(read_zip_tables(fetch_bytes(api["url"], LABEL), "~", LABEL))


CONFIG = {
    "name": "FDA 橙皮书整份文件（专利和独占期）",
    "source_type": "api",
    "url_pattern": "fda.gov/media/76860",
    "api": {"url": URL},
    "api_fetcher": iter_orangebook_files,
}
