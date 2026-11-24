"""CDE 信息公开各张表的一行列表数据 → (身份, 标题, 日期, 正文字段)。见 fetch/json_list.py。

字段值原样保留（企业名的分号、注册分类的写法都照站上），规范化在清洗层做；正文字段用站上表头的中文名。
没在表格里显示的内部编号（*CODE、ROW_ID）不进正文，原行整份留在 structured_data.raw。
"""

import re

from fetch.extractors.dates import normalize_date

# 受理号（clean/identifiers.py 的同一种写法）：只用来认“是不是受理号”，不用来丢行
_ACCEPT = re.compile(r"(?:[CJ][XY][HSZ][LSBZ]|JT[HSZ])[0-9]{7}")


def _accept(row) -> str:
    """站上的受理号原样；空的、写“无”的、“/”之类的给空。"""
    value = (row.get("acceptid") or "").strip()
    return value if re.search(r"[A-Za-z0-9]", value) and value != "无" else ""


def _key(row, *codes) -> str:
    """行的身份：受理号；没有受理号就用站上的内部编号（*CODE），都没有给空（这一行不出记录，读取会记下）。"""
    return _accept(row) or next((f"{c}:{row[c]}" for c in codes if row.get(c)), "")


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def acceptance_row(row):
    """受理品种信息（getMenuListHc）。"""
    key, name = _key(row, "acceptidCODE"), _text(row.get("drgnamecn"))
    fields = {"受理号": _accept(row), "药品名称": name, "药品类型": _text(row.get("drugtype")),
              "申请类型": _text(row.get("applytype")), "企业名称": _text(row.get("companys")),
              "承办日期": _text(row.get("createdate"))}
    return key, f"受理品种信息：{name}（{fields['受理号']}）", normalize_date(fields["承办日期"]), fields


def implied_license_row(row):
    """临床试验默示许可（getCliniCalList）：站上不给日期。"""
    key, name = _key(row, "nidCODE"), _text(row.get("drgnamecn"))
    fields = {"受理号": _accept(row), "药品名称": name, "申请人": _text(row.get("companys")),
              "适应症": _text(row.get("lcmsxkIndication")), "注册分类": _text(row.get("lcmsxkRegisterkind"))}
    return key, f"临床试验默示许可：{name}（{fields['受理号']}）", "", fields


_NOTICE = {  # (接口, noticeType) → 公示阶段
    ("breakthrough", 0): "拟纳入（公示中）", ("breakthrough", 1): "已纳入",
    ("priority", 1): "拟纳入（公示中）", ("priority", 2): "已纳入",
}


def _notice_row(kind, label, row):
    """突破性治疗 / 优先审评：受理号是身份；优先审评写“无”的行用站上的公示编号 pridCODE。"""
    # 同一受理号可以有几次申请（SYS6010 CXSL2300094 两次纳入突破性治疗，申请日期不同）：身份是受理号 + 申请日期，
    # 申请日期从拟公示到纳入名单不变
    accept, applied = _accept(row), _text(row.get("applyDate") or row.get("createdate"))
    key = _key(row, "pridCODE", "bcaidCODE", "acceptidCODE")
    key = f"{key}|{applied}" if key and applied else key
    name = _text(row.get("drgnamecn"))
    stage = _NOTICE.get((kind, row.get("noticeType")), _text(row.get("noticeType")))
    fields = {"受理号": accept or _text(row.get("acceptid")), "药品名称": name,
              "注册申请人": _text(row.get("company")), "申请日期": _text(row.get("applyDate") or row.get("createdate")),
              "公示日期": _text(row.get("noticeDate")), "公示截止日期": _text(row.get("endNoticeDate")),
              "公示阶段": stage}
    if row.get("rareDiseaseDrug"):
        fields["是否为罕见病药物"] = _text(row.get("rareDiseaseDrug"))
    date = normalize_date(fields["公示日期"]) or normalize_date(fields["申请日期"])
    return key, f"{label}：{name}（{fields['受理号']}）", date, fields


def breakthrough_row(row):
    return _notice_row("breakthrough", "突破性治疗品种", row)


def priority_row(row):
    return _notice_row("priority", "优先审评品种", row)


def data_protection_row(row):
    """药品试验数据保护（getYpsysjbhpzList）：接口里有页面不显示的受理号。"""
    # 一个受理号可以批几个规格，各有批准文号：身份是受理号 + 批准文号
    key, name = _key(row, "acceptidCODE"), _text(row.get("drgnamecn"))
    key = f"{key}|{_text(row.get('pzwh'))}" if key and row.get("pzwh") else key
    fields = {"受理号": _accept(row), "药品名称": name, "上市许可持有人": _text(row.get("holder")),
              "注册分类": _text(row.get("registerkind")), "规格": _text(row.get("formcn")),
              "批准文号": _text(row.get("pzwh")), "批准日期": _text(row.get("pzdate")),
              "数据保护期": _text(row.get("sjbhQx")), "数据保护截止日期": _text(row.get("sjbhEnddate")),
              "状态": _text(row.get("status")), "备注": _text(row.get("remarks"))}
    return key, f"药品试验数据保护：{name}（{fields['受理号']}）", normalize_date(fields["批准日期"]), fields


def conditional_row(row):
    """附条件批准上市品种（getFtjpzqdList）：一个品种一行，下面挂各适应症（list）。没有受理号，身份是药名 + 持有人。
    每个适应症的状态（研究进行中 / 已常规批准 / 已注销）站上原地改，改了就是这一条的新版本。"""
    name, holder = _text(row.get("ypmc")), _text(row.get("ssxkcyr"))
    if not name:
        return "", "", "", {}
    fields = {"药品名称": name, "上市许可持有人": holder}
    dates = []
    for n, item in enumerate(row.get("list") or [], 1):
        date = normalize_date(_text(item.get("bcftjpzDate")))
        dates.append(date)
        parts = [f"批准日期 {date}" if date else "", f"状态 {_text(item.get('state'))}" if item.get("state") else "",
                 f"注册证有效期至 {_text(item.get('ypzczsyxq'))}" if item.get("ypzczsyxq") else ""]
        fields[f"适应症{n}"] = _text(item.get("instruction")) + ("（" + "，".join(p for p in parts if p) + "）"
                                                                if any(parts) else "")
    return f"{name}|{holder}", f"附条件批准上市品种：{name}（{holder}）", max(dates, default=""), fields


# ── 规范化字段（原值不动，另出一份，进 extra）──────────────────────────────────────────
_COMPANY_SPLIT = re.compile(r"[;；]")
_NO_COMPANY = re.compile(r"^[\s/／—\-–]*$")  # “/”“— — — —”：站上表示“无”的占位
_CLASS = re.compile(r"(\d+(?:\.\d+)*)\s*类?")
_DRUG_TYPES = ("化药", "中药", "治疗用生物制品", "预防用生物制品", "生物制品", "体外诊断试剂", "体外试剂")


def normalized(fields: dict) -> dict:
    """企业/申请人/持有人拆成列表（去占位、去重，不分大小写）；注册分类取出数字代码（“化学药品5.1类”→“5.1”）；
    药品类型空着、类型写进了别的列（站上错位，审计 #7）的，记 warnings，值不改。"""
    out = {}
    for name in ("企业名称", "申请人", "注册申请人", "上市许可持有人"):
        if fields.get(name):
            seen, companies = set(), []
            for part in _COMPANY_SPLIT.split(fields[name]):
                part = part.strip()
                if part and not _NO_COMPANY.match(part) and part.casefold() not in seen:
                    seen.add(part.casefold())
                    companies.append(part)
            out["companies"] = companies
            break
    match = _CLASS.search(fields.get("注册分类") or "")
    if match:
        out["registration_class"] = match.group(1)
    warnings = []
    if "药品类型" in fields and not fields["药品类型"]:
        warnings.append("药品类型为空")
    for name in ("申请类型", "注册分类"):
        if fields.get(name) in _DRUG_TYPES:
            warnings.append(f"{name}里写的是药品类型：{fields[name]}")
    if warnings:
        out["warnings"] = warnings
    return out
