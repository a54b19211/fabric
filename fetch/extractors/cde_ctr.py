"""药物临床试验登记与信息公示平台（www.chinadrugtrials.org.cn）：列表页、详情页特解（M56）。

列表（clinicaltrials.searchlist.dhtml?currentpage=N，从新到旧，每页 20 条）：每行的链接是 javascript:void(0)，详情页的编号放在
链接的 id 属性里（页面脚本 getDetail 用它提交表单）；详情页的网址是 clinicaltrials.searchlistdetail.dhtml?id=<编号>，
直接打开就行（不靠会话）。总条数写在分页栏的“共 N 条记录”。
详情页：整页是一堆 table.searchDetailTable（th 是标签、td 是值，一行可以有几对），里面套着 table.subSearch（试验药、对照药、入选标准、
终点指标）；每个标签和值都按页面顺序写进正文，一个不丢（联系人也在，原件照存；清洗层再删，见 clean/clean_text.py）。
页面上“目前是第 N 个试验 / 共 M 个试验”随列表位置变，不进正文，否则每次新登记都让整个列表的页面出新版本。
"""

import re

from lxml import html as lhtml

from fetch.extractors.dates import normalize_date

DETAIL_URL = "https://www.chinadrugtrials.org.cn/clinicaltrials.searchlistdetail.dhtml?id="
_TOTAL = re.compile(r"共\s*<i>\s*(\d+)\s*</i>\s*条记录")
_REGISTRY_NO = re.compile(r"CTR\d{8,12}")
_SPACES = re.compile(r"[\s 　]+")
_LABEL = re.compile(r"([^:：]*)[:：](.*)", re.S)
_DETAIL_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")  # 新登记是 32 位十六进制，老登记有 122_p 这样的短编号


def _root(page):
    return lhtml.fromstring(getattr(page, "html_content", None) or str(page))


def list_urls(page, base_url="") -> list[str]:
    """列表页上每一行的详情页网址（按页面顺序，同一行的几个链接只算一个）。"""
    seen, urls = set(), []
    for found in _root(page).xpath("//table[contains(@class,'searchTable')]//a[contains(@onclick,'getDetail')]/@id"):
        found = found.strip()
        if _DETAIL_ID.fullmatch(found) and found not in seen:
            seen.add(found)
            urls.append(DETAIL_URL + found)
    return urls


def list_total(page) -> int | None:
    """分页栏上的“共 N 条记录”；读不到是 None。"""
    found = _TOTAL.search(getattr(page, "html_content", None) or str(page))
    return int(found.group(1)) if found else None


# ---- 详情页 ----------------------------------------------------------------------------------------------


def _squeeze(text: str) -> str:
    return _SPACES.sub(" ", text or "").strip()


def _cell_lines(cell) -> list[str]:
    """一个单元格里的文字，一行一行（<br> 换行）；只读输入框的格子（申请人名称）取框里的值，带框前的序号。"""
    inputs = cell.xpath(".//input[@value]")
    if inputs:
        return [f"{n}. {_squeeze(box.get('value'))}" for n, box in enumerate(inputs, 1) if _squeeze(box.get("value"))]
    node = lhtml.fromstring(lhtml.tostring(cell))
    for br in node.xpath(".//br"):
        br.tail = "\n" + (br.tail or "")
    return [line for line in (_squeeze(part) for part in node.text_content().split("\n")) if line]


def _cell(lines: list[str]) -> str:
    """表格行里的一个格子：几行用 " / " 连起来，格子里的竖线转义，不破坏管道表格。"""
    return " / ".join(lines).replace("|", "\\|")


def _label(cell) -> str:
    return _squeeze(" ".join(cell.itertext())).rstrip(":：").strip()


def _own_rows(table) -> list:
    return table.xpath("./tr | ./tbody/tr")


class _Page:
    """一次遍历：正文各行（out）、(标签, 值各行) 的清单（pairs，按页面顺序）、试验药和对照药的表格行（grids）。"""

    def __init__(self):
        self.out, self.pairs, self.grids = [], [], {}

    def line(self, text: str) -> None:
        if text:
            self.out.append(text)

    def block(self, lines: list[str]) -> None:
        """表格块：前后各空一行，清洗层按空行分块，整块保留。"""
        if lines:
            self.out.extend(["", *lines, ""])

    def table(self, table, label=None) -> list[str]:
        """一张表 → 正文行。含标签的行（th 配 td）写成“**标签**: 值”；th 一行加后面只有 td 的行是栏目表（写成管道表格）；
        只有 td 的行是列表项。套着的表（td 里的 table）接在标签行后面。"""
        lines, header, grid_rows = [], None, []

        def flush():
            nonlocal header, grid_rows
            if header and grid_rows:
                lines.extend(self._pipe(header, grid_rows))
            elif header:
                lines.append("| " + " | ".join(header) + " |")
            else:
                lines.extend("- " + " | ".join(row) for row in grid_rows)
            header, grid_rows = None, []

        for tr in _own_rows(table):
            cells = tr.xpath("./th | ./td")
            if not cells:
                continue
            if all(c.tag == "th" for c in cells):
                flush()
                header = [_cell(_cell_lines(c)) or _label(c) for c in cells]
                continue
            if all(c.tag == "td" for c in cells):
                grid_rows.append([_cell(_cell_lines(c)) for c in cells])
                if label in ("试验药", "对照药"):
                    self.grids.setdefault(label, []).append([_cell_lines(c) for c in cells])
                continue
            flush()
            lines.extend(self._pairs(cells))
        flush()
        return lines

    @staticmethod
    def _pipe(header, rows) -> list[str]:
        cut = len(header)
        out = ["| " + " | ".join(header) + " |", "|" + "---|" * cut]
        out.extend("| " + " | ".join((row + [""] * cut)[:cut]) + " |" for row in rows)
        return out

    def _pairs(self, cells) -> list[str]:
        """一行里 th、td 轮着排：th 是标签，后面的 td 是它的值。th 后面直接又是 th（主要研究者的序号）：前一个当序号写出来。"""
        lines, label = [], None
        for cell in cells:
            if cell.tag == "th":
                if label is not None:
                    lines.append(f"**序号**: {label}" if label.isdigit() else f"**{label}**:")
                label = _label(cell)
                continue
            name, label = label or "", None
            nested = cell.xpath(".//table")
            if nested:
                lines.append(f"**{name}**:")
                inner = []
                for sub in nested:
                    inner.extend(self.table(sub, label=name))
                lines.extend(["", *inner, ""])
                self.pairs.append((name, []))
                continue
            values = _cell_lines(cell)
            self.pairs.append((name, values))
            lines.append(f"**{name}**: " + " / ".join(values) if values else f"**{name}**:")
        if label is not None:
            lines.append(f"**序号**: {label}" if label.isdigit() else f"**{label}**:")
        return lines

    def walk(self, node) -> None:
        for child in node:
            if not isinstance(child.tag, str) or child.tag in ("script", "style", "form", "input", "button"):
                self.line(_squeeze(child.tail))
                continue
            classes = (child.get("class") or "").split()
            if child.tag == "table":
                self.block(self.table(child))
            elif "searchDetailPartTit" in classes:
                self.line("## " + _squeeze(child.text_content()))
            elif "sDPTit2" in classes:
                self.line("### " + _squeeze(child.text_content()))
            elif "panel-title" in classes:
                self.line("## " + _squeeze(child.text_content()))
            else:
                self.line(_squeeze(child.text))
                self.walk(child)
            self.line(_squeeze(child.tail))


def _first(pairs, name):
    for label, values in pairs:
        if label == name and values:
            return values
    return []


def _kv(lines):
    """“中文通用名:xxx”这样一行一项 → {标签: 值}。只在第一个冒号（半角或全角）处切开，值原样保留（规格里还有冒号，
    “10mL：90mg” 的全角冒号不改成半角）。"""
    found = {}
    for line in lines:
        parts = _LABEL.match(line)
        if parts and parts.group(1).strip():
            found.setdefault(parts.group(1).strip(), parts.group(2).strip())
    return found


_DRUG_KEYS = {"中文通用名": "name_cn", "英文通用名": "name_en", "商品名称": "trade_name", "剂型": "dosage_form", "规格": "strength"}


def _drugs(rows) -> list[dict]:
    """试验药、对照药的表格行：每个药一行，取中文通用名、英文通用名、商品名称、剂型、规格；用法用量、用药时程只留在正文里。"""
    drugs = []
    for row in rows:
        info = _kv([line for cell in row[1:] for line in cell])  # 第一格是序号
        drug = {name: info[key] for key, name in _DRUG_KEYS.items() if info.get(key)}
        if drug:
            drugs.append(drug)
    return drugs


def _fields(pairs, grids) -> dict:
    def text(name):
        return _squeeze(" ".join(_first(pairs, name)))

    drug_name = text("药物名称")
    name, _, former = drug_name.partition("曾用名")
    related = text("相关登记号")
    applicant = re.sub(r"\s*/\s*", "/", " ".join(_first(pairs, "申请人名称"))).strip("/ ")
    fields = {
        "registry_no": text("登记号"), "trial_status": text("试验状态"),
        "first_public_date": normalize_date(text("首次公示信息日期")), "applicant_name": applicant,
        "drug_name": _squeeze(name), "drug_type": text("药物类型"), "accept_no": text("临床申请受理号"),
        "indication": text("适应症"), "title_professional": text("试验专业题目"), "title_plain": text("试验通俗题目"),
        "protocol_no": text("试验方案编号"), "trial_phase": text("试验分期"), "related_regnos": related,
    }
    former_names = [n for n in re.split(r"[、,，;；/\s]+", former.lstrip(":：").strip()) if n]
    if former_names:
        fields["former_names"] = former_names
    if related:
        fields["related_regno_list"] = _REGISTRY_NO.findall(related)
    for label, key in (("试验药", "trial_drugs"), ("对照药", "control_drugs")):
        drugs = _drugs(grids.get(label, []))
        if drugs:
            fields[key] = drugs
    return {key: value for key, value in fields.items() if value}


def extract_ctr_detail(page) -> dict:
    """详情页 → {title, publish_date, body_text, attachment_links, extra}。认不出登记号就抛错（读不到，不存半截页面）。"""
    root = _root(page)
    accordion = root.xpath("//*[@id='accordion']")
    if not accordion:
        raise RuntimeError("详情页没有登记内容（找不到 #accordion）")
    walker = _Page()
    walker.walk(accordion[0])
    extra = _fields(walker.pairs, walker.grids)
    if not _REGISTRY_NO.fullmatch(extra.get("registry_no", "")):
        raise RuntimeError("详情页读不到登记号")
    return {
        "title": extra.get("title_professional") or extra.get("title_plain") or extra["registry_no"],
        "publish_date": extra.get("first_public_date", ""),
        "body_text": "\n".join(walker.out),
        "attachment_links": [],
        "extra": extra,
    }
