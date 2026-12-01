"""国家药品审评中心（CDE）详情页特解"""
import re

from fetch.extractors.dates import normalize_date
from fetch.extractors.text_tools import block_text

# 指导原则的版本状态（站上 5 种写法，2026-11-24）→ 统一的三种；没见过的写法原样
_STATUS = {"颁布": "现行", "中心批准": "现行", "废止": "废止", "已废止": "废止", "征求意见": "征求意见稿"}
_SCOPE_SPLIT = re.compile(r"[,，、;；\s]+")


def guideline_fields(rows: list[tuple[str, str]]) -> dict:
    """指导原则信息表的 (名称, 值) 各行 → extra：适用范围（拆成列表）、专业分类、版本状态（原样和统一写法），
    以及附件开头要带的说明（clean_stage.attachment_with_parent）。"""
    info = {name: value for name, value in rows}
    scope = [s for s in _SCOPE_SPLIT.split(info.get("适用范围", "")) if s]
    status = info.get("版本状态", "")
    extra = {"scope": scope, "category": info.get("专业分类", ""), "status": status,
             "status_norm": _STATUS.get(status, status)}
    extra["attachment_about"] = [f"{label}：{value}" for label, value in (
        ("适用范围", "、".join(scope)), ("专业分类", extra["category"]), ("版本状态", extra["status_norm"])) if value]
    return {k: v for k, v in extra.items() if v}


# 化学药品目录集（/hymlj/detailPage/…）：页面脚本把一条数据填进 table.drug-lists 的 td#<id>；页面 id → extra 的键
_DRUG_CATALOG_IDS = {
    "ypmc": "name_cn", "ypmcen": "name_en", "hxcf": "ingredient", "spm": "brand_cn", "spmen": "brand_en", "jx": "dosage_form",
    "gg": "strength", "cbzj": "is_reference", "pzwh": "approval_no", "scpzrq": "approved_on", "ssxkzcyr": "holder",
    "sccs": "manufacturer", "sllb": "catalog_class"}
_DRUG_CATALOG_LABELS = {
    "ypmc": "药品名称", "ypmcen": "药品名称（英文）", "hxcf": "活性成分", "spm": "商品名", "spmen": "商品名（英文）", "jx": "剂型",
    "gg": "规格", "cbzj": "参比制剂", "pzwh": "批准文号/注册证号", "scpzrq": "批准日期", "ssxkzcyr": "上市许可持有人",
    "sccs": "生产厂商", "sllb": "收录类别"}
_NO_VALUE = {"", "暂无"}  # 页面脚本：接口没给这一项写“暂无”，没有这个键的留空


def _cell_text(page, page_id: str) -> str:
    els = page.css(f"table.drug-lists td#{page_id}")
    return " ".join(els[0].get_all_text(separator="", strip=True).split()) if els else ""  # 页面上老记录的英文名里夹着换行


def drug_catalog_fields(page) -> dict:
    """目录集详情页的字段表 → extra。空值（留空或“暂无”）不进 extra（键缺失就是没有）；
    活性成分原文照存（ingredient）并按中文分号拆成列表（ingredients）；规格带上下角标时另存页面 HTML（strength_html）；
    页面上有说明书、审评报告的下载链接（td#smsContent / td#spbgContent 里有 a）记 has_instruction / has_review_report，不下载。"""
    extra = {}
    for page_id, key in _DRUG_CATALOG_IDS.items():
        value = _cell_text(page, page_id)
        if value in _NO_VALUE:
            continue
        extra[key] = value
        if page_id == "gg" and page.css("table.drug-lists td#gg sub, table.drug-lists td#gg sup"):
            extra["strength_html"] = page.css("table.drug-lists td#gg")[0].html_content
    if extra.get("ingredient"):
        extra["ingredients"] = [part.strip() for part in re.split(r"[；;]", extra["ingredient"]) if part.strip()]
    for page_id, key in (("smsContent", "has_instruction"), ("spbgContent", "has_review_report")):
        if page.css(f"td#{page_id} a"):
            extra[key] = True
    return extra


def drug_catalog_text(page) -> str:
    """字段表逐行写成“标签：值”，供全文检索；没有值的行不写。"""
    rows = ((label, _cell_text(page, page_id)) for page_id, label in _DRUG_CATALOG_LABELS.items())
    return "\n".join(f"{label}：{value}" for label, value in rows if value not in _NO_VALUE)


def _table_page(page, result) -> None:
    """没有正文区的页面：目录集详情页（table.drug-lists）或指导原则的信息表（table.layui-table）。"""
    if page.css("table.drug-lists"):
        result["body_text"] = drug_catalog_text(page)
        result["extra"] = drug_catalog_fields(page)
        return
    info_table = page.css("table.layui-table")
    if info_table:
        rows = info_table[0].css("tr:not(.adviceInput)")
        result["body_text"] = "\n".join(row.get_all_text(separator=" ", strip=True) for row in rows)
        cells = [[c.get_all_text(separator=" ", strip=True) for c in row.css("td, th")] for row in rows]
        result["extra"] = guideline_fields([(c[0], c[1]) for c in cells if len(c) >= 2])

# 文件下载链接：/main/att/download/<id>、/zdyz/downloadAtt?idCODE=…，或者网址直接以文件后缀结尾
_FILE_LINK = re.compile(r"/att/download/|downloadAtt|\.(?:pdf|docx?|xlsx?|zip|rar|wps)(?:\?|$)", re.I)


def extract_cde_detail(page) -> dict:
    result = {
        "title": "",
        "publish_date": "",
        "body_text": "",
        "attachment_links": [],
        "extra": {},
    }

    # 标题：meta ArticleTitle，其次 div.news_detail_title
    meta_title = page.css("meta[name='ArticleTitle']")
    if meta_title:
        result["title"] = meta_title[0].attrib.get("content", "").strip()
    if not result["title"]:
        els = page.css("div.news_detail_title")
        if els:
            result["title"] = els[0].get_all_text(strip=True)

    # 日期：meta PubDate，格式 20260403 → 2026-04-03
    date_els = page.css("meta[name='PubDate']")
    if date_els:
        raw = date_els[0].attrib.get("content", "").strip()
        result["publish_date"] = normalize_date(raw)

    # 正文：div.new_detail_content（新版）或 div.new_detail_content_old（旧版）。
    # 指导原则专栏（/zdyz/）的详情页没有正文区，只有一张信息表（名称、适用范围、版本状态……），取它的各行（不含“意见留言”）。
    body_els = page.css("div.new_detail_content") or page.css("div.new_detail_content_old")
    body_el = body_els[0] if body_els else None
    if body_el:
        result["body_text"] = block_text(body_el.html_content)  # 按段落分行，行内的加粗、链接不断句
    else:
        _table_page(page, result)

    # 以前这里在正文里找“申请人”“企业名称”后面的几个字当 drug_name / manufacturer，抽出来的多是半句话
    # （“(以下简称申请人)可以在提交……”），不再抽：extra 为空

    # 附件：div.relatedNews 里的文件下载链接；指导原则专栏是信息表里指向 /zdyz/downloadAtt 的链接。
    # relatedNews 里还有“相关新闻”的页面链接（/main/news/viewInfoCommon/…、/main/newspic/view/…）：那是别的页面，不是附件
    related = page.css("div.relatedNews")
    for a in related[0].css("a") if related else page.css("a[href*='downloadAtt']"):
        href = a.attrib.get("href", "")
        name = a.get_all_text(strip=True) or "未命名附件"
        if href and _FILE_LINK.search(href):
            if href.startswith("/"):
                href = "https://www.cde.org.cn" + href
            result["attachment_links"].append({"name": name, "url": href})

    return result
