"""
接口站点的字段映射：把接口原始记录转换成与 route_webpage 相同的标准解析结果结构（site_crawler 用）。

字段映射规则（field_map）：
  - 普通 key：用点号路径从原始记录取值，如 "openfda.brand_name.0"
  - 候选链（list）：按顺序取值，返回第一个非空，如
    ["openfda.generic_name.0", "product_description"]。用于同一语义字段在
    原始记录里分散多处、且各自覆盖率不均的情况（openFDA 召回记录尤甚）。
  - "__const__:值"：固定常量，如 "__const__:药品召回"
"""

import json

from fetch.extractors.dates import normalize_date
from store.record_models import make_uuid


def _get_nested(record: dict, dotted_key) -> str:
    """字符串展示映射（点号路径，如 "openfda.brand_name.0"）：保留0/False，缺字段、None及空字符串仍展示为空。

    也接受「候选路径列表」：按顺序尝试，返回第一个非空值。
    为什么需要：同一语义字段在原始记录里往往有多个落点，且分布极不均匀。
    openFDA 的 `openfda` 子对象在召回类记录里大部分是空 `{}`，只有品牌名在
    顶层 `product_description` 里以整段描述的形式存在。单一路径会让字段在
    多数记录上直接变空（实测 10 条召回记录只有 3 条有 openfda），而整段
    描述又不能当规范名用。候选链把「结构化优先、原文兜底」的取舍放进配置，
    不写死在代码里。
    """
    if isinstance(dotted_key, (list, tuple)):
        for key in dotted_key:
            val = _get_nested(record, key)
            if val:
                return val
        return ""

    if not dotted_key:
        return ""
    if dotted_key.startswith("__const__:"):
        return dotted_key.split(":", 1)[1]

    val = record
    for part in dotted_key.split("."):
        if isinstance(val, dict):
            val = val.get(part, "")
        elif isinstance(val, list):
            try:
                val = val[int(part)]
            except (IndexError, ValueError):
                return ""
        else:
            return ""
    return str(val) if val is not None else ""


def _extract_extra_value(record: dict, spec) -> object:
    """按 extra_fields 的规格从原始记录取值。

    支持三种写法：
      - "a.b.c"：普通点号路径，返回字符串（取不到返回 ""）
      - {"path": "a.b.c", "type": "list"}：路径指向列表，返回 List[str]
      - {"path": "a.b.c", "type": "list", "key": "name"}：路径指向 dict 列表，取每项的 key 字段
      - {"path": "a.b.c", "type": "int"}：解析为整数，未知/非法返回 None（真实0保留）
    """
    if isinstance(spec, dict):
        path = spec.get("path", "")
        vtype = spec.get("type", "str")
        key = spec.get("key", "")
    else:
        path = spec
        vtype = "str"
        key = ""

    if not path:
        if vtype == "int":
            return None
        if vtype == "list":
            return []
        return ""

    node = record
    for part in path.split("."):
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (IndexError, ValueError):
                node = None
                break
        else:
            node = None
            break
        if node is None:
            break

    if vtype == "list":
        if not isinstance(node, list):
            return []
        if key:
            return [
                str(it.get(key, "")).strip()
                for it in node
                if isinstance(it, dict) and it.get(key) not in (None, "")
            ]
        return [str(it) for it in node if it not in (None, "")]

    if vtype == "int":
        if isinstance(node, bool):
            return None
        try:
            return int(node) if node is not None else None
        except (TypeError, ValueError):
            return None

    return str(node) if node is not None else ""


def _record_to_markdown(record: dict, title: str) -> str:
    """把原始记录转成简单 Markdown，方便质检和存储。"""
    lines = [f"# {title}" if title else "# (无标题)", ""]
    for k, v in record.items():
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        lines.append(f"**{k}**: {v}")
    return "\n".join(lines)


def record(site, key, title, publish_date, markdown, url, *, category="", summary="", extra=None, drug_name="",
           manufacturer="") -> dict:
    """一条标准记录：读取函数（站点配置里的 api_fetcher）每读到一条就 yield 一个这样的字典。
    site 来源编号；key 这条记录在来源里不变的编号（DOI、公告号、链接…），记录号是 uuid5(site:key)，同一个 key 再读到
    就是同一条记录（内容变了存成新版本）；title 标题；publish_date 来源写的发布日期（认不出就是空）；markdown 正文
    （“# 标题”开头，原文有小节的写“## 小节名”，没有的不加）；url 原文链接；category 一个词的类别；summary 摘要
    （只留前 500 字，给画像分类用）；extra 来源特有的字段（原样进 facts.extra）；drug_name、manufacturer 来源写明的药名、
    企业名（进 facts.structured，没有就是空）。读不到的一条 yield ItemUnreadable。"""
    return {
        "uuid": make_uuid(f"{site}:{key}"), "title": title, "publish_date": normalize_date(publish_date),
        "markdown": markdown, "source_url": url, "source_site": site, "parse_method": "api",
        "structured_data": {"title": title, "publish_date": normalize_date(publish_date), "category": category,
                            "summary": (summary or "")[:500], "drug_name": drug_name or "",
                            "manufacturer": manufacturer or ""},
        "attachment_links": [], "sniffed_meta": {}, "extra": extra or {},
    }


def to_result(site_key: str, profile: dict, record: dict) -> tuple[dict, dict | None]:
    """接口原始记录 → (标准解析结果, 保留的接口原始字段)。拉取函数已经给出标准解析结果的，原样用它，
    此时没有另外的原始字段（返回 None）。"""
    field_map = profile.get("field_map", {})
    uid_field = profile.get("uid_field", "")  # 站点指定用哪个字段做 UUID 种子

    if "uuid" in record and "markdown" in record and "structured_data" in record \
            and (record.get("source_site") or record.get("parse_method")):
        if not record.get("uuid"):
            src = record.get("source_url", json.dumps(record, sort_keys=True))
            record = {**record, "uuid": make_uuid(f"{site_key}:{src}")}
        return record, None

    uid_src = _get_nested(record, uid_field) if uid_field else json.dumps(record, sort_keys=True)
    doc_uuid = make_uuid(f"{site_key}:{uid_src}")
    title = _get_nested(record, field_map.get("title", ""))
    publish_date = normalize_date(_get_nested(record, field_map.get("publish_date", "")))
    summary = _get_nested(record, field_map.get("summary", ""))
    drug_name = _get_nested(record, field_map.get("drug_name", ""))
    manufacturer = _get_nested(record, field_map.get("manufacturer", ""))
    category = _get_nested(record, field_map.get("category", ""))

    markdown = _record_to_markdown(record, title)

    # source_url：优先用 field_map 指定的字段，其次 record 自带，最后用配置的 base_url
    source_url_field = field_map.get("source_url", "")
    source_url = (
        _get_nested(record, source_url_field)
        or profile.get("api", {}).get("base_url", "")
    )

    # sniffed_meta：由 field_map 中 "sniffed_meta.*" 前缀的键组装，供置信度评估使用
    sniffed_meta = {
        k.split(".", 1)[1]: _get_nested(record, v)
        for k, v in field_map.items()
        if k.startswith("sniffed_meta.")
    }

    base_result = {
        "uuid": doc_uuid,
        "title": title,
        "publish_date": publish_date,
        "markdown": markdown,
        "structured_data": {
            "title": title,
            "publish_date": publish_date,
            "category": category,
            "summary": summary[:500] if summary else "",
            "drug_name": drug_name,
            "manufacturer": manufacturer,
        },
        "parse_method": "api",
        "attachment_links": record.get("attachment_links") or [],  # 拉取函数给出附件链接（如港交所的公告 PDF）就带上
        "source_url": source_url,
        "source_site": site_key,
        "sniffed_meta": sniffed_meta,
    }

    # 保留额外字段（用于 hkex 等站点）
    for key in ["stock_code", "stock_name", "stock_id", "announcement_type"]:
        if key in record:
            base_result[key] = record[key]

    # extra_fields：按配置从原始记录抽取来源特有字段，写入 extra
    extra_fields = profile.get("extra_fields", {})
    if extra_fields:
        extra = {k: _extract_extra_value(record, v) for k, v in extra_fields.items()}
        if extra:
            base_result["extra"] = extra

    return base_result, record
