"""FDA 警告信（Warning Letters）：列表走官网表格的数据接口（一页 100 行，按发布日期从新到旧），每行再读一封信的网页。

- 列表：www.fda.gov/datatables/views/ajax（警告信页面自己的表格就是从这里取数；不用登录）。一行：发布日期、发信日期、
  公司名（链到信）、签发办公室、主题、回复函、结案函。站上总数在 recordsTotal。
- 一封信：标题里有 MARCS-CMS 号和日期；“Delivery Method / Reference # / Product”三栏；收信公司和地址；签发办公室；信文。
- 联系人：收信人姓名、职务不进正文（这里就不取）；信文里的称呼行、ATTN 后的人名、落款、抄送、邮箱、电话由清洗按
  clean.clean_text 的 WARNING_LETTER_CONTACT_RULE 去掉，原件保留。
- 限速：和别的 fda.gov 来源走同一个限速门（排队、不并发）；www.fda.gov 的 robots.txt 写明 Crawl-Delay 30，所以每个请求之前
  再过一道警告信自己的门（GATE，30 秒，这台机器上所有进程共用），两次至少隔 30 秒。
- 续读：前 resume_at 条只给占位、不发请求；列表页在一个进程里缓存 30 分钟（回填一段读三四封，不必每段重取列表）。
"""

from __future__ import annotations

import re
import time
from typing import Iterator

import httpx
from lxml import html as lxml_html

from fetch import rate, transport
from fetch.api_fields import record
from store.record_models import FabricError, ItemUnreadable

SITE = "fda_warning_letters"
ORIGIN = "https://www.fda.gov"
LIST_URL = ORIGIN + "/datatables/views/ajax"
PAGE = 100
LIST_TTL = 1800.0
GATE, GATE_SECONDS = "fda_warning_letters", 30.0
_VIEW_PATH = "/inspections-compliance-enforcement-and-criminal-investigations/compliance-actions-and-activities/warning-letters"
LIST_PARAMS = {
    "_drupal_ajax": "1", "_wrapper_format": "drupal_ajax", "pager_element": "0", "view_args": "",
    "view_base_path": _VIEW_PATH.lstrip("/") + "/datatables-data", "view_display_id": "warning_letter_solr_block",
    "view_name": "warning_letter_solr_index", "view_path": _VIEW_PATH, "draw": "1",
    # 发布日期从新到旧；同一天的再按发信日期、公司名排，翻页时同一天的几十封不互相串位
    "order[0][column]": "0", "order[0][dir]": "desc", "order[1][column]": "1", "order[1][dir]": "desc",
    "order[2][column]": "2", "order[2][dir]": "asc",
}
FEI = re.compile(r"\bFEI(?:\s*(?:No\.?|Number|#))?\s*[:#]?\s*(\d{7,10})\b")
MARCS = re.compile(r"MARCS-CMS\s*(\d+)")
_LIST_CACHE: dict[int, tuple[float, int, list]] = {}
_BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "tr", "pre"}


def _text(node) -> str:
    """一个元素的文字：<br> 当换行，空白规整，每行去首尾空白。"""
    for br in node.iter("br"):
        br.tail = "\n" + (br.tail or "")
    raw = node.text_content()
    lines = [re.sub(r"[ \t\r\f\v ]+", " ", line).strip() for line in raw.split("\n")]
    return "\n".join(line for line in lines if line)


def _cell_text(cell: str) -> str:
    return _text(lxml_html.fragment_fromstring(cell or "<span></span>", create_parent="div")).replace("\n", " ")


def _cell_date(cell: str) -> str:
    found = re.search(r'datetime="(\d{4}-\d{2}-\d{2})', cell or "")
    return found.group(1) if found else _cell_text(cell)


def parse_row(cells: list) -> dict:
    """列表的一行 → 网址和列表上的几栏。"""
    link = re.search(r'href="([^"]+)"', cells[2] or "")
    url = link.group(1) if link else ""
    if url.startswith("/"):
        url = ORIGIN + url
    return {
        "url": url, "posted_date": _cell_date(cells[0]), "letter_issue_date": _cell_date(cells[1]),
        "company_name": _cell_text(cells[2]), "issuing_office": _cell_text(cells[3]), "subject": _cell_text(cells[4]),
        "response_letter": _cell_text(cells[5]) if len(cells) > 5 else "",
        "closeout_letter": _cell_text(cells[6]) if len(cells) > 6 else "",
    }


def _list_page(start: int) -> tuple[int, list[dict]]:
    """列表的一页（从第 start 行起 100 行）：(站上总数, 行)。同一进程里 30 分钟内不重取。"""
    cached = _LIST_CACHE.get(start)
    if cached and time.monotonic() - cached[0] < LIST_TTL:
        return cached[1], cached[2]
    transport.note_list()
    rate.wait(GATE, GATE_SECONDS)
    try:
        resp = transport.get(LIST_URL, {**LIST_PARAMS, "start": str(start), "length": str(PAGE)}, timeout=60)
    except httpx.HTTPError as exc:
        raise FabricError("source_read_failed", f"FDA 警告信列表读取失败（第 {start} 行起）：{type(exc).__name__}") from None
    if resp.status_code in (401, 403):
        raise FabricError("source_refused", f"FDA 警告信列表被拒绝：HTTP {resp.status_code}，停下不绕")
    if resp.status_code != 200:
        raise FabricError("source_read_failed", f"FDA 警告信列表读取失败：HTTP {resp.status_code}（第 {start} 行起）")
    try:
        data = resp.json()
        total, rows = int(data["recordsTotal"]), [parse_row(cells) for cells in data["data"]]
    except (ValueError, KeyError, TypeError, IndexError):
        raise FabricError("source_read_failed", "FDA 警告信列表不是预期的表格数据（站点可能改版）") from None
    _LIST_CACHE[start] = (time.monotonic(), total, rows)
    return total, rows


def _dl_fields(main) -> dict:
    """信头的“Delivery Method / Reference # / Product”和收信公司、地址、签发办公室（收信人姓名、职务不取）。"""
    out = {}
    for dl in main.iter("dl"):
        label = None
        for child in dl:
            if child.tag == "dt":
                label = _text(child).rstrip(":").strip()
                continue
            if child.tag != "dd" or not label:
                continue
            if label == "Recipient":
                if child.find_class("field--name-field-recipient-name") or child.find_class("field--name-field-recipient-title"):
                    continue
                if "mailto:" in lxml_html.tostring(child, encoding="unicode") or "<!--" in lxml_html.tostring(child, encoding="unicode")[:200]:
                    continue
                address = child.find_class("address")
                if address:
                    out["company_address"] = ", ".join(_text(address[0]).split("\n"))
                    country = address[0].find_class("country")
                    if country:
                        out["company_country"] = _text(country[0])
                elif _text(child) and "company_name" not in out:
                    out["company_name"] = _text(child).replace("\n", " ")
            elif label == "Issuing Office":
                if not child.find_class("address") and "issuing_office" not in out:
                    out["issuing_office"] = _text(child).replace("\n", " ")
            elif label in ("Delivery Method", "Reference #", "Product"):
                out[{"Delivery Method": "delivery_method", "Reference #": "reference_number",
                     "Product": "product"}[label]] = _text(child).replace("\n", " ")
    return out


def _letter_nodes(main) -> list:
    """信文所在的元素：信头最后一条横线（<hr>）之后的兄弟元素；没有横线的老页面取不在信头几栏（dl）里的段落。"""
    hrs = list(main.iter("hr"))
    if not hrs:
        return [node for node in main.iter("p") if not any(a.tag == "dl" for a in node.iterancestors())]
    siblings = list(hrs[-1].getparent())
    return siblings[siblings.index(hrs[-1]) + 1:]


def _leaf_blocks(node) -> list:
    """一个元素里最小的段落块（p、标题、列表项、表格行……）；它自己就是不再套段落的块时就是它自己。"""
    if not isinstance(node.tag, str) or node.tag in ("script", "style", "aside", "nav"):
        return []
    inner = [n for n in node.iter() if n.tag in _BLOCKS and n is not node]
    if node.tag in _BLOCKS and not any(n.tag in ("p", "li", "tr") for n in inner):
        return [node]
    return [n for n in inner if not any(c.tag in ("p", "li", "tr") for c in n.iterdescendants())]


def _render(item) -> str:
    """一个段落块写成 Markdown 的一段：小标题 ###、列表项 -、表格行 | … |，其余原样。"""
    text = _text(item)
    if not text:
        return ""
    if item.tag in ("h2", "h3", "h4", "h5", "h6") and len(text) < 200:
        return "### " + text.replace("\n", " ")
    if item.tag == "li":
        return "- " + text.replace("\n", " ")
    if item.tag == "tr":
        return "| " + " | ".join(_text(c).replace("\n", " ") for c in item if c.tag in ("td", "th")) + " |"
    return text


def _letter_paragraphs(main) -> list[str]:
    """信文的段落，一段一项。"""
    return [text for node in _letter_nodes(main) for item in _leaf_blocks(node) if (text := _render(item))]


def parse_letter(page_html: str, row: dict) -> dict:
    """一封信的网页 → 标准记录。row 是列表上的那一行（列表的几栏比网页上的全）。"""
    tree = lxml_html.fromstring(page_html)
    mains = tree.xpath('//article[@id="main-content"]') or tree.xpath("//main") or [tree]
    main = mains[0]
    for junk in main.xpath(".//script|.//style|.//aside|.//nav"):
        junk.getparent().remove(junk)
    h1 = main.xpath(".//h1")
    heading = _text(h1[0]).replace("\n", " ") if h1 else row.get("company_name", "")
    marcs = MARCS.search(heading)
    fields = _dl_fields(main)
    paragraphs = _letter_paragraphs(main)
    body = "\n\n".join(paragraphs)
    company = fields.get("company_name") or row.get("company_name", "")
    title = f"{company} — FDA Warning Letter" + (f" MARCS-CMS {marcs.group(1)}" if marcs else "")
    head = [("Posted Date", row.get("posted_date")), ("Letter Issue Date", row.get("letter_issue_date")),
            ("Company", company), ("Company Address", fields.get("company_address")),
            ("Issuing Office", row.get("issuing_office") or fields.get("issuing_office")),
            ("Subject", row.get("subject")), ("Product", fields.get("product")),
            ("Delivery Method", fields.get("delivery_method")), ("Reference #", fields.get("reference_number")),
            ("MARCS-CMS", marcs.group(1) if marcs else ""), ("Response Letter", row.get("response_letter")),
            ("Closeout Letter", row.get("closeout_letter"))]
    markdown = f"# {title}\n\n" + "\n".join(f"**{k}**: {v}" for k, v in head if v) + "\n\n## Letter\n\n" + body + "\n"
    extra = {
        "marcs_cms": marcs.group(1) if marcs else "", "reference_number": fields.get("reference_number", ""),
        "letter_issue_date": row.get("letter_issue_date", ""), "posted_date": row.get("posted_date", ""),
        "company_name": company, "company_address": fields.get("company_address", ""),
        "company_country": fields.get("company_country", ""),
        "issuing_office": row.get("issuing_office") or fields.get("issuing_office", ""),
        "subject": row.get("subject", ""), "product": fields.get("product", ""),
        "delivery_method": fields.get("delivery_method", ""),
        "response_letter": row.get("response_letter", ""), "closeout_letter": row.get("closeout_letter", ""),
        "fei_numbers": sorted(set(FEI.findall(body))),
        "amended": bool(re.search(r"\bAMENDED\b", body[:600])),
    }
    out = record(SITE, row["url"].removeprefix(ORIGIN), title, row.get("letter_issue_date") or row.get("posted_date"),
                 markdown, row["url"], category="警告信", summary=row.get("subject", ""), extra=extra)
    out["structured_data"]["manufacturer"] = company
    return out


def _read_letter(row: dict) -> dict:
    """读一封信；没读到重读一次（隔一个限速间隔），还不行记为读不到。被拒绝（401/403）停下。"""
    why = ""
    for _attempt in range(2):
        rate.wait(GATE, GATE_SECONDS)
        try:
            resp = transport.get(row["url"], timeout=60)
        except httpx.HTTPError as exc:
            why = type(exc).__name__
            continue
        if resp.status_code in (401, 403):
            raise FabricError("source_refused", f"FDA 警告信页面被拒绝：HTTP {resp.status_code}，停下不绕")
        if resp.status_code == 404:
            raise ItemUnreadable(row["url"], "HTTP 404：信已撤下或改了网址")
        if resp.status_code != 200:
            why = f"HTTP {resp.status_code}"
            continue
        text = resp.text
        if "captcha" in text[:20000].lower():
            raise FabricError("source_refused", "FDA 警告信页面要求验证，停下不绕")
        parsed = parse_letter(text, row)
        if "## Letter\n\n\n" in parsed["markdown"] or parsed["markdown"].rstrip().endswith("## Letter"):
            raise ItemUnreadable(row["url"], "信文为空（页面结构没认出来）")
        return parsed
    raise ItemUnreadable(row["url"], f"FDA 警告信读取失败（已重读一次）：{why}")


def iter_warning_letters(api_cfg: dict) -> Iterator[dict | None | ItemUnreadable]:
    """从新到旧逐封给出。max_records>0 只读这么多封（试读）。"""
    resume_at = int(api_cfg.get("resume_at") or 0)
    limit = int(api_cfg.get("max_records") or 0)
    start = (resume_at // PAGE) * PAGE
    for _ in range(start):
        yield None  # 续读：前面几页上一段读过了，不再取列表
    position, given = start, 0
    while True:
        total, rows = _list_page(start)
        if not rows:
            return
        for row in rows:
            position += 1
            if position <= resume_at:
                yield None
                continue
            if not row["url"].startswith(ORIGIN + "/"):
                yield ItemUnreadable(row["url"] or f"row {position}", "列表这一行没有信的链接")
                continue
            try:
                yield _read_letter(row)
            except ItemUnreadable as unread:
                yield unread
            given += 1
            if limit and given >= limit:
                return
        start += PAGE
        if start >= total:
            return
