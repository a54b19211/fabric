"""CDE 信息公开各张表的一行列表数据 → (身份, 标题, 日期, 正文字段)。见 fetch/json_list.py。

字段值原样保留（企业名的分号、注册分类的写法都照站上），规范化在清洗层做；正文字段用站上表头的中文名。
没在表格里显示的内部编号（*CODE、ROW_ID）不进正文，原行整份留在 structured_data.raw。

突破性治疗、优先审评的行身份（M38-R1）：一行是一次纳入，同一受理号、同一申请日期可以有好几行（百利 BL-B01D1，CXSL2101249，
站上 8 行），所以身份是 受理号|申请日期|站上这一行自己的内部编号。选哪个内部编号：它必须在同一行从“拟公示”变成“纳入”时不变
（拟公示→纳入是同一条记录的新版本）。原行里的编号：
  突破性治疗  bcaidCODE、bcnidCODE（每行各一个，同受理号同申请日期的几行互不相同）、acceptidCODE（受理号级，几行相同，区分不了）
  优先审评    pridCODE（每行都有，1938 行各不相同）、paidCODE（老行没有）、acceptidCODE
选的是 bcnidCODE（突破性治疗）和 pridCODE（优先审评）：各是名单里这一行（公示记录）自己的编号；bcaid/paid 是申请级的外键，
老行没有（优先审评 106 行没有 paidCODE）。
依据（库里没有一条“拟公示→纳入”前后都读到过的记录，没法直接对比，下面是间接证据）：
  1. 库里有多个版本的记录只有 3 条，全是同日期多行被并成一条后各次读到不同行的翻转，noticeType 都是 1，没有拟公示→纳入的；
     这几次读到的行里 bcaidCODE、bcnidCODE 都不同、acceptidCODE 相同，说明两个编号都是行级的。
  2. 现行 507 条突破性治疗里拟纳入（noticeType 0）只有 1 条（YL202），优先审评 1938 条里拟公示（1）0 条、代码 3 有 6 条：
     拟公示的行转成纳入后没有留下来，说明站上是同一行原地改状态（noticeType 0→1、1→2/3），行自己的编号不变。
  3. 老写法（M38 以前）优先审评已经把 pridCODE 当“站上的公示编号”用。
没核实到的：站上若转纳入时换了行编号，拟公示那条会留在库里不动（同一份名单里出现两条）。核实办法：YL202（CXSL2200455）
公示到 2026-11-30，转纳入后重读，库里该受理号仍是 1 条记录、2 个版本；若变成 2 条，把 _ROW_CODE 换成 bcaidCODE / paidCODE。
现库里的版本身份不回改，新规则只管以后读到的（清库重采时生效）。
"""

import re
from datetime import date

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


PRIORITY_STAGE_3 = "终止程序"  # 优先审评站上阶段代码 3 在页面上显示的字（M38-R3；11-26 真站核：页面脚本 xxgk 列表的模板里 noticeType 3 显示"终止程序"，0 显示"作废"）
_NOTICE = {  # (接口, noticeType) → 公示阶段
    ("breakthrough", 0): "拟纳入（公示中）", ("breakthrough", 1): "已纳入",
    ("priority", 0): "作废", ("priority", 1): "拟纳入（公示中）", ("priority", 2): "已纳入", ("priority", 3): PRIORITY_STAGE_3,
}
_ROW_CODE = {"breakthrough": "bcnidCODE", "priority": "pridCODE"}  # 行自己的内部编号，见开头的字段说明


def _stage(kind, row) -> str:
    """公示阶段：认识的代码映射成页面上的字；没见过的代码写成“未知代码:<代码>”，不只留数字；没有代码给空。"""
    code = row.get("noticeType")
    if code is None or code == "":
        return ""
    return _NOTICE.get((kind, code)) or f"未知代码:{code}"


def _notice_key(kind, row) -> str:
    """名单一行一条记录：受理号|申请日期|行内部编号；没有受理号（优先审评写“无”）用 内部编号名:编号|申请日期。
    申请日期和内部编号从拟公示到纳入都不变。"""
    accept, applied = _accept(row), _text(row.get("applyDate") or row.get("createdate"))
    code = _text(row.get(_ROW_CODE[kind]))
    if accept:
        return "|".join(part for part in (accept, applied, code) if part)
    base = _key(row, _ROW_CODE[kind], "acceptidCODE")
    return f"{base}|{applied}" if base and applied else base


def _notice_row(kind, label, row):
    """突破性治疗 / 优先审评：一行一条记录，身份见 _notice_key。"""
    accept, key = _accept(row), _notice_key(kind, row)
    name = _text(row.get("drgnamecn"))
    stage = _stage(kind, row)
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


_ACCEPT_YEAR = re.compile(r"(?:[CJ][XY][HSZ][LSBZ]|JT[HSZ])([0-9]{2})[0-9]{5}")


def implied_license_extra(fields: dict) -> dict:
    """默示许可的规范化字段（M38-R6）：normalized + 受理年份。名单不给日期：accept_year 是受理号里的两位年份补成四位
    （CXHL2601182 → 2026），accept_year_from 写明来源，不是许可日期。受理号不合规则、年份不在 2011 到明年的，两个键都不写。"""
    out = normalized(fields)
    found = _ACCEPT_YEAR.fullmatch(fields.get("受理号") or "")
    year = 2000 + int(found.group(1)) if found else 0
    if 2011 <= year <= date.today().year + 1:
        out["accept_year"], out["accept_year_from"] = year, "accept_no"
    return out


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
