"""加工层：来源版本 → 清洗后的正文（设计 v3 §3.3“解析与清洗”）。

结果按（来源版本, 处理器版本）存为派生数据，所以这里是纯函数：不联网、不碰库，同样输入永远同样输出。

清洗只做两件事：
1. 删整行的模板/导航（面包屑、打印本页、分享到、上一篇/下一篇、页码、Cookie 横幅……），
   模式见 BOILERPLATE_PATTERNS；
   一行里只要还有别的内容就保留——宁可留一行噪声，也不能丢一句“未见”“不推荐”“【更正】”。
2. 规范空白：行内连续空白（含全角空格、不换行空格、制表符）→ 一个半角空格，去行首尾空白。
   其它字符一律不改（不做全角转半角、不改大小写），这样下游引用的原话还能在原件里逐字找到。

每段都带回指原件的定位：
- Markdown / 纯文本：source = 原输入字符串里的 [start, end)；
  normalize_whitespace(原文[start:end]) == 段文本（测试逐段验证）。
- 临床登记：source = JSON pointer（来自投影时记下的 locators）。
- 文献：source = 原始 JSON 字符串里标题/摘要字符串字面量的 [start, end)（不含两侧引号），外加 JSON pointer。
- WHO 疫情通报（v12）：source = 原件 JSON pointer（/Title、/Overview……）+ 该节内的块序号；HTML 转换后的
  文字不是原件子串，不给字符偏移。

不编造：没有正文就返回空 text，并在 warnings 里说明（no_body / no_abstract / summary_missing ...），不补写。
"""

from __future__ import annotations

import json
import re
from json.decoder import scanstring

# Any rule change is a new version: results are stored per processor version and earlier artifacts are kept
# (what each version changed: git log -p clean/clean_text.py).
# v25 期间加了 cde_ctr 联系方式规则：当时正式库没有 cde_ctr 记录，其余来源输出不变，所以没升版本
# v13 (2026-11-17): the texts Fabric assembles from fields carry Markdown headings, so the knowledge base can split
# them by section: ClinicalTrials ("# title", one "## label key" per field, site list and result tables last and
# marked index=False), openFDA label / enforcement records ("## field" per field, empty fields left out); ChiCTR
# pages lose the pure contact lines (CONTACT_RULE). Texts that have no headings of their own get none.
# v14 (2026-11-17): openFDA label fields that hold an HTML table (the *_table fields) are written as Markdown tables
# (same converter as the WHO notices): an HTML table is one unsplittable block for the knowledge base, and the long
# ones got no vector at all.
# v15 (2026-11-21): NMPA attachments get their own cleaned text: the parent notice's title, document number and date
# on top (clean_stage.attachment_with_parent), long pipe tables split into groups that each repeat the header
# (group_pipe_tables), so the knowledge base never cuts inside a row and every piece of a table has its header.
# v16 (2026-11-21, NMPA round-2 audit): an NMPA attachment's text has a single level-1 heading that carries the real
# attachment name and the parent notice's title, document number and date, so the knowledge base's heading breadcrumb
# brings that context into every chunk; its sub-headings follow clean/headings.py (the same rule as the pages, levels by
# numbering pattern), private-use characters are removed or mapped to visible symbols.
# v17 (2026-11-21): stars in NMPA attachment text (Excel cells, PDF lines) are escaped too, not only Word text.
# v18 (2026-11-21, NMPA round-3 audit): attachment title = the whole title block (or the full link text), "附件2 ："
# prefix noise normalized; stars escaped only where they could pair; header-less tables get a header; a PDF attachment
# with unreadable glyphs carries the warning attachment_missing_glyphs:<pages>.
# v19 (2026-11-21): follows attachment_parse v7 (a column-name row with one merged cell is the table header).
# v20 (2026-11-21, NMPA round-4 audit): follows attachment_parse v8; headings (clean/headings.py): a numbered question
# ending with "？" is a heading even with a full stop earlier; with "附件N" separators the document-title heading before
# them is at the separators' level and a separator absorbs the title right below it ("附件1 严重缺陷(举例)"); TOC dot
# leaders and page numbers are removed; "目录" is never a heading. The attachment title skips a leading "附件N" and stops
# after a title that is a heading.
# v21 (2026-11-21, NMPA round-5 audit): follows attachment_parse v9; a bare "附件N" separator absorbs the title right
# below it even when the two are longer than 40 chars, or when one short line ("申请编号：（自动带入）") sits between them.
# v22 (2026-11-21, final check 6): follows attachment_parse v10.
# v23 (2026-11-23, real WeKnora chunk audit): follows attachment_parse v11; a bare "附件N" separator also absorbs the
# plain short line right below it (one line, at most 40 chars, no colon, no closing punctuation) as its name.
# Table groups and the repeated "# title（续）" of long attachments every 1500 chars (was 3000), so with the
# knowledge base chunk_size 2000 every chunk starts at a group with its header.
# v24 (2026-11-23, chunk audit 2): follows attachment_parse v12.
PROCESSOR_VERSION = "datafabric.clean_text.v25"

# ---------------------------------------------------------------- 空白与语言

_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_INLINE_SPACE = re.compile(r"\s+")  # Python 的 \s 含 　、 、\t 等 Unicode 空白


def _norm_line(line: str) -> str:
    return _INLINE_SPACE.sub(" ", line).strip()


def normalize_whitespace(text: str) -> str:
    """逐行规范空白并丢掉空行，行之间用 \\n。

    公开出来是为了让调用方/测试能验证：对原文 [source.start, source.end) 做同样处理，得到的就是段文本。
    """
    lines = (_norm_line(x) for x in _LINE_BREAK.split(text))
    return "\n".join(x for x in lines if x)


_HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_LATIN = re.compile(r"[A-Za-z]")
# 一个汉字大致相当于 3 个拉丁字母的信息量（英文平均词长约 5、中文词平均约 1.5 字），按此折算后再比占比。
_LATIN_PER_HAN = 3.0
_ZH_MIN_SHARE = 0.7
_EN_MAX_SHARE = 0.3


def detect_language(text: str) -> str:
    """按汉字与拉丁字母的折算占比判断语言；数字、符号不计。没有任何文字 → unknown。

    中文公告里夹几个英文缩写（ALT、ULN、mg/kg）仍算 zh；两种文字都占相当比例才算 mixed。
    """
    han = len(_HAN.findall(text or ""))
    latin = len(_LATIN.findall(text or "")) / _LATIN_PER_HAN
    if han + latin == 0:
        return "unknown"
    share = han / (han + latin)
    if share >= _ZH_MIN_SHARE:
        return "zh"
    if share <= _EN_MAX_SHARE:
        return "en"
    return "mixed"


def _result(text, segments, language, removed_lines, warnings):
    return {
        "processor_version": PROCESSOR_VERSION,
        "text": text,
        "segments": segments,
        "language": language,
        "removed_lines": removed_lines,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 长表格分组

TABLE_GROUP_CHARS = 1500  # 一组表格最多这么多字（知识库 cn_regulatory 一块 2000 字：一组连表头放得进一块，块从组的开头起）
_TABLE_SEPARATOR = re.compile(r"\|(?:\s*:?-{3,}:?\s*\|)+")


def group_pipe_tables(text: str, max_chars: int = TABLE_GROUP_CHARS) -> str:
    """Markdown 管道表格太长时分成几组：每组以表头行和分隔行开头，组之间空一行。知识库按空行切块，切点只会落在
    组和组之间，不会切在一行中间，切开后每块都有表头。一行本身超过上限的，自成一组（不切行）。其余文字原样不动。"""
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        if (lines[i].lstrip().startswith("|") and i + 1 < len(lines)
                and _TABLE_SEPARATOR.fullmatch(lines[i + 1].strip())):
            header, rule, j = lines[i], lines[i + 1], i + 2
            group = [header, rule]
            size = len(header) + len(rule) + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                row = lines[j]
                if len(group) > 2 and size + len(row) + 1 > max_chars:
                    out.extend(group + [""])
                    group, size = [header, rule], len(header) + len(rule) + 2
                group.append(row)
                size += len(row) + 1
                j += 1
            out.extend(group)
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


# ---------------------------------------------------------------- 模板行

# 面包屑的分隔符与每一节：每节不得含句读（，。；！？等），这样“首页 > 新闻 发布了通报，未见死亡病例。”这种
# 真正的句子不会被当成面包屑。
_SEP = r"[>＞»›→]"
_CRUMB = r"[^>＞»›→，。；！？,;!?]{1,40}"
_LOCATION = r"(?:当前位置|您的位置|你的位置|您现在的位置|所在位置)\s*[：:]\s*"
_SENTENCE_END = r"[，。；！？,;!?]"

# 工具栏按钮：一行全由这些按钮（可带【】[]（）括号）组成才删。
_TOOLBAR_WORDS = (r"(?:打印本页|打印此页|打印|关闭窗口|关闭本页|关闭|收藏本页|加入收藏|收藏"
                  r"|返回顶部|返回列表|返回)")
_FONT = r"[【\[]?\s*字体\s*[：:]?\s*(?:[【\[]?\s*[大中小]\s*[】\]]?\s*){2,3}[】\]]?"
_TOOLBAR_TOKEN = r"(?:[【\[（(]\s*" + _TOOLBAR_WORDS + r"\s*[】\]）)]|" + _TOOLBAR_WORDS + r"|" + _FONT + r")"

# 每条都对“规范空白后的整行”做 fullmatch：只匹配整行就是模板的情况。
BOILERPLATE_PATTERNS = [
    # 面包屑：“首页 > 新闻中心 > 药品监管”“当前位置：首页 > 公告”，以及单独一行“首页”导航链接
    re.compile(r"(?:" + _LOCATION + r")?(?:首页|主页|网站首页)(?:\s*" + _SEP + r"\s*" + _CRUMB + r")*\s*"
               + _SEP + r"?"),
    # 不以首页开头、但带“当前位置：”前缀的面包屑：“当前位置：新闻中心 > 公告”
    re.compile(_LOCATION + _CRUMB + r"(?:\s*" + _SEP + r"\s*" + _CRUMB + r")*"),
    # 工具栏：“【字体：大 中 小】 打印本页 关闭窗口”“[关闭窗口]”“字体：[大] [中] [小]”
    re.compile(_TOOLBAR_TOKEN + r"(?:[\s|｜/·]*" + _TOOLBAR_TOKEN + r")*"),
    # 分享栏：“分享到：微信 微博”；尾部不得有句读，避免误删正文句子
    re.compile(r"分享到\s*[：:]?[^，。；！？,;!?]{0,60}"),
    # 移动端二维码提示：“扫一扫在手机打开当前页”
    re.compile(r"(?:手机|微信)?扫一扫\s*"
               r"(?:在手机(?:上)?(?:打开|查看|阅读)(?:当前页|本页)|分享到(?:微信|朋友圈))?"),
    # 上一篇/下一篇导航：必须带冒号；“上一篇研究显示……”这种句子不删
    re.compile(r"(?:上一篇|下一篇|上一条|下一条)\s*[：:][^。！？]{0,100}"),
    # 无障碍跳转链接
    re.compile(r"(?i)(?:skip to (?:main )?content|skip navigation|跳转到主要内容|跳过导航)"),
    # Cookie 横幅：以“We use cookies / This site uses cookies”开头的短句，或单独的 Cookie 设置按钮
    re.compile(r"(?i)(?:we use cookies|this (?:web)?site uses cookies|本(?:网)?站使用\s*cookies?)\b.{0,200}"),
    re.compile(r"(?i)(?:accept (?:all )?cookies|reject (?:all )?cookies|manage cookies"
               r"|cookie (?:settings|preferences|policy))"),
    # 页码行：“— 3 —”“- 12 -”“第 3 页 共 10 页”“Page 3 of 10”；单独一个数字不删（可能是正文里的编号）
    re.compile(r"[—\-–－]{1,3}\s*\d{1,4}\s*[—\-–－]{1,3}"),
    re.compile(r"第\s*\d{1,4}\s*页(?:\s*[，,/、]?\s*共\s*\d{1,4}\s*页)?"),
    re.compile(r"(?i)page\s+\d{1,4}(?:\s+of\s+\d{1,4})?"),
]


# 站点模板：整块删除（删整块，每段在原文里仍是连续区间，偏移照样回指）。
# lead：标题之后、第一段实质正文之前的导航块（每行都匹配其中一条，或整块不超过 20 字）；
# footer：在正文前四分之一之后，第一个以这些标记开头的块及其后全部（版权、订阅、站点导航尾巴）。
SITE_TEMPLATES = {
    "fiercepharma": {
        "lead": [re.compile(p) for p in (
            r"Fierce\s+(?:Pharma|Biotech|Healthcare|Life Sciences).*",
            r"(?:Advertise|About Us|Subscribe|Resources|Events|Podcasts|Webinars|Whitepapers|Survey)",
            r"(?:Pharma|Vaccines|Asia|Manufacturing|Facilities|Recalls|Warning Letters|Marketing)",
            r"(?:Cell & Gene Therapy|Drug Delivery|Executives|Special Reports|Fierce 50)",
            r"(?:Oncology|Supply Chain|AI and Machine Learning|Awards|Outsourcing Awards)",
            r"(?:Innovation Awards|Pharma Marketing Awards|Industry Events)",
        )],
        "footer": ("Let Google know we are your trusted source.", "©", "All rights reserved", "Terms of use",
                   "Privacy Policy"),
        "footer_lines": ("Connect", "Let's Talk"),  # 整行就是这个词（页尾导航栏）
    },
}
# 旧采集器把登记页改写成叙述段落，再把原文附在这个标题下（documents 库存里的 ChiCTR 全部如此）
_REWRITE_APPENDIX = re.compile(r"#{1,6}\s*原始注册信息\s*")


def _block_text(block):
    return "\n".join(n for n in (_norm_line(x) for x, _ in block[1]) if n)


def _skip_rewrite_appendix(blocks):
    """Rewritten registry pages keep only what follows their appendix heading → (blocks, dropped lines)."""
    for i, block in enumerate(blocks):
        if block[0] == "heading" and _REWRITE_APPENDIX.fullmatch(_block_text(block)):
            return blocks[i + 1:], sum(len(b[1]) for b in blocks[:i + 1])
    return blocks, 0


def _is_lead_block(block, template):
    text = _block_text(block)
    lines = [x for x in text.split("\n") if x]
    return len(text) <= 20 or all(any(p.fullmatch(x) for p in template["lead"]) for x in lines)


def _drop_lead(blocks, template):
    """The site navigation before the body (a first heading stays) → (kept heading, rest, dropped lines)."""
    keep, start, dropped = [], 0, 0
    if blocks[0][0] == "heading":
        keep, start = [blocks[0]], 1
    while start < len(blocks) and _is_lead_block(blocks[start], template):
        dropped += len(blocks[start][1])
        start += 1
    return keep, blocks[start:], dropped


def _drop_footer(rest, template):
    """The site footer: from the first footer block past the first quarter of the text → (rest, dropped lines)."""
    total = sum(len(_block_text(b)) for b in rest)
    seen = 0
    for j, block in enumerate(rest):
        text = _block_text(block)
        if seen > total // 4 and (text.startswith(template["footer"])
                                  or text.split("\n")[0] in template.get("footer_lines", ())):
            return rest[:j], sum(len(b[1]) for b in rest[j:])
        seen += len(text)
    return rest, 0


def _apply_templates(blocks, site):
    """返回（保留的块, 删掉的行数）。"""
    blocks, dropped = _skip_rewrite_appendix(blocks)
    template = SITE_TEMPLATES.get(site or "")
    if not template or not blocks:
        return blocks, dropped
    keep, rest, lead = _drop_lead(blocks, template)
    rest, footer = _drop_footer(rest, template)
    return keep + rest, dropped + lead + footer


def is_boilerplate(line: str) -> bool:
    norm = _norm_line(line)
    return bool(norm) and any(p.fullmatch(norm) for p in BOILERPLATE_PATTERNS)


# ---------------------------------------------------------------- Markdown

_HEADING = re.compile(r"#{1,6}(?:\s|$)")
_LIST_ITEM = re.compile(r"(?:[-*+•·]|\d{1,3}[.)、]|[（(]\d{1,3}[)）])\s")
_HTML_TABLE_OPEN = re.compile(r"(?i)<table\b")
_HTML_TABLE_CLOSE = re.compile(r"(?i)</table\s*>")


def _lines_with_offsets(text):
    """按 \\r\\n / \\r / \\n 切行，返回 (行内容, 内容在原文中的起点)；行内容不含换行符。"""
    out, pos = [], 0
    for m in _LINE_BREAK.finditer(text):
        out.append((text[pos:m.start()], pos))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], pos))
    return out


def _content_span(line, offset):
    """一行去掉首尾空白后在原文里的 [start, end)。"""
    lead = len(line) - len(line.lstrip())
    return offset + lead, offset + len(line.rstrip())


def clean_markdown(text: str, *, source_id: str | None = None, contact_source: str | None = None) -> dict:
    """网页/公告/附件解析出的 Markdown 或纯文本。

    按空行分块；标题行单独成段；列表、表格（| 管道表格与 <table>…</table> HTML 表格）整块保留。
    表格块内部不做模板行判断：单元格里出现“首页”“打印本页”是数据，不是导航。
    普通块中间夹了一行模板：删掉这行，并在此处断段——这样每段在原文里仍是连续区间，偏移可逐字回指。
    source_id 是站点（documents 库存按原站）：SITE_TEMPLATES 里有它的，再按站点模板整块删导航和页尾。
    documents 库存里被旧采集器“改写成叙述段落 + 原文附录”的登记页，只保留“原始注册信息”之后的原文部分。
    contact_source：只按这个来源去联系人（邮箱、电话的值等），不套站点模板——附件（带公告头）用它，附件不是网页。
    """
    if source_id in FIELD_RECORD_SOURCES:
        return clean_field_record(text or "", source_id=source_id)
    scanner = _MarkdownBlocks()
    contacts = 0
    letter = _LetterContacts()
    who = contact_source or source_id
    press = _PressContacts() if who in PRESS_CONTACT_SOURCES else None
    for line, offset in _lines_with_offsets(text or ""):
        pieces = _contact_pieces(who, line, offset, letter, press)
        if pieces is None:
            scanner.feed(line, offset)
            continue
        contacts += 1
        for piece, at in pieces:
            scanner.feed(piece, at)
    scanner.flush()  # 没有闭合的 <table> 也照样整块保留到结尾，不丢内容
    blocks, dropped = _apply_templates(scanner.blocks, source_id)
    body, segments = _markdown_segments(blocks)
    warnings = [] if body else ["no_body"]
    if contacts:
        warnings.append("excluded_by_rule:" + (WARNING_LETTER_CONTACT_RULE if source_id == "fda_warning_letters" else CONTACT_RULE))
    return _result(body, segments, detect_language(body), scanner.removed + dropped + contacts, warnings)


# FDA 警告信（fda_warning_letters）信文里的联系人：收信人姓名、职务读取时就没取（fetch/extractors/fda/warning_letters.py）；
# 这里去掉称呼行（Dear Mr. X: / To Ms. Y:）、落款（Sincerely 那一段和紧跟的署名段）、抄送段（cc:），
# 以及不管在哪一段的邮箱、电话、“ATTN:”和“contact”后面的人名（只去值）。公司名、地址、FEI 号、办公室名照留。原件保留
WARNING_LETTER_CONTACT_RULE = "datafabric.warning_letter_contact_rule.v1"
_LETTER_SALUTATION = re.compile(r"^(?:Dear\b[^:]{0,120}|To\s+(?:Mr|Ms|Mrs|Dr|Mx|Messrs|Sir|Madam)\b[^:]{0,100}):\s*$")
_LETTER_SIGN = re.compile(r"^(?:Sincerely|Respectfully|Regards|Best regards)\b", re.I)
_LETTER_CC = re.compile(r"^(?:cc|CC|Cc)\s*:")
_LETTER_VALUE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+"
    r"|(?<![\d-])(?:\+?1[-.\s])?(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?:\s*(?:x|ext\.?)\s*\d{1,5})?(?![\d-])"
    r"|(?<=ATTN:)\s*(?:(?:Mr|Ms|Mrs|Dr)\.\s+)?[A-Z][A-Za-z'\-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][A-Za-z'\-]+){0,2}"
    r"|(?<=contact )(?:(?:Mr|Ms|Mrs|Dr)\.\s+)[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+)?"
    # “please contact: Jane Doe at …”“contact Jane Doe, Compliance Officer”：名在 contact 后、后面跟 at / by / via / 逗号 / 括号
    r"|(?<=contact)(?::\s*|\s+)[A-Z][a-z'\-]+(?:\s+[A-Z]\.)?\s+[A-Z][a-z][A-Za-z'\-]*(?=\s*(?:,|\(|\bat\b|\bby\b|\bvia\b|$))")


# 新闻稿稿末的联系人块（规矩“联系人姓名、邮箱、电话在清洗时去掉”）：“Investor Relations / Media Contact / 投资者关系 /
# 媒体联系”这类标题行起，下面的姓名、职务、邮箱、电话整行去掉，直到下一个 Markdown 标题、一行长句（超过 160 字）、
# 或“About …/关于…/Forward-Looking…/前瞻性…/Source:”这类另起一节的行。标题后面直接跟着人的（“Media: Jane Doe, …”）这一行也去。
# 只对新闻稿类来源（PRESS_CONTACT_SOURCES）；企业新闻稿（M64）落成来源后把它的来源号加进来。原件保留
PRESS_CONTACT_SOURCES = frozenset({"sec_8k", "roche", "rss_press", "fda_press", "hkex"})
_PRESS_HEAD_WORDS = (
    r"(?:Investor\s+Relations|Investor(?:s)?(?:\s+and\s+Media)?(?:\s+(?:Contacts?|Inquiries|Enquiries))?"
    r"|Media(?:\s+(?:and\s+Investors?|Relations|Contacts?|Inquiries|Enquiries))?|Press(?:\s+(?:Contacts?|Office))?"
    r"|Contacts?|For\s+(?:further\s+|more\s+)?information,?\s+(?:please\s+)?contact"
    r"|投资者关系|投资者联系(?:人|方式)?|媒体联系(?:人|方式)?|媒体联络|媒体垂询|新闻联络(?:人)?|投資者關係|媒體聯絡|媒體查詢)")
_PRESS_HEAD = re.compile(r"^(?:#{1,6}\s*)?(?:\*\*|__)?\s*" + _PRESS_HEAD_WORDS
                         + r"\s*(?:\*\*|__)?\s*[:：]?\s*(?:\*\*|__)?\s*$", re.I)
_PRESS_HEAD_INLINE = re.compile(r"^(?:\*\*|__)?\s*" + _PRESS_HEAD_WORDS + r"\s*(?:\*\*|__)?\s*[:：]\s*\S", re.I)
_PRESS_NEXT_SECTION = re.compile(
    r"^(?:#{1,6}\s|(?:\*\*|__)?\s*(?:About\b|关于|關於|Forward[-\s]Looking|前瞻性|Cautionary|Source\s*:|SOURCE\b|来源[:：]))",
    re.I)


def _contact_pieces(source_id, line, offset, letter, press):
    """这一行里的联系人：None 表示原样；否则 [(片, 起点)]，整行去掉是 [("", 起点)]（和模板行一样在此处断段）。"""
    if press is not None and press.drop(line):
        return [("", offset)]  # 新闻稿稿末“投资者关系 / 媒体联系”整块：标题、姓名、职务、邮箱、电话整行去
    if (source_id == "chictr" and _CHICTR_CONTACT.match(line.strip())) or (
            source_id == "cde_ctr" and _CTR_CONTACT.match(line.strip())):
        return [("", offset)]
    if source_id == "fda_warning_letters":
        # 警告信：称呼行、落款、抄送整行去；邮箱、电话、ATTN 和“联系某某”后的人名只去值（WARNING_LETTER_CONTACT_RULE）
        return letter.pieces(line, offset)
    if source_id in CONTACT_VALUE_SOURCES:
        # 别的栏里夹着邮箱、电话（研究者“职称”栏填了邮箱）：只去值，人名、单位名留
        return _ctr_value_pieces(line, offset, _CTR_VALUE if source_id == "cde_ctr" else _CONTACT_VALUE)
    return None


class _PressContacts:
    """drop(行) 为真表示这一行属于稿末联系人块、整行去掉。"""

    def __init__(self):
        self.inside = False

    def drop(self, line):
        stripped = line.strip()
        if _PRESS_HEAD.match(stripped) or (_PRESS_HEAD_INLINE.match(stripped) and len(stripped) <= 160):
            self.inside = True
            return True
        if not self.inside:
            return False
        if not stripped:
            return True
        if _PRESS_NEXT_SECTION.match(stripped) or len(stripped) > 160 or stripped.startswith("|"):
            self.inside = False
            return False
        return True


class _LetterContacts:
    """一行一行地看警告信正文：pieces(行, 起点) 是 None 表示这一行原样；否则是 [(片, 起点)]，整行去掉就是 [("", 起点)]。
    落款：Sincerely 起的这一段到空行，再加下一个不空的段（署名、职务、办公室）。抄送：cc: 起的这一段。"""

    def __init__(self):
        self.mode = None  # None / "sign"（落款段里）/ "await"（落款段完了，等署名段）/ "name"（署名段里）/ "cc"

    def pieces(self, line, offset):
        stripped = line.strip()
        if self.mode is not None:
            if not stripped:
                self.mode = {"sign": "await", "await": "await", "name": None, "cc": None}[self.mode]
                return None
            if self.mode == "await":
                self.mode = "name"
            return [("", offset)]
        if _LETTER_SIGN.match(stripped):
            self.mode = "sign"
            return [("", offset)]
        if _LETTER_CC.match(stripped):
            self.mode = "cc"
            return [("", offset)]
        if _LETTER_SALUTATION.match(stripped):
            return [("", offset)]
        spans = [m.span() for m in _LETTER_VALUE.finditer(line)]
        if not spans:
            return None
        out, pos = [], 0
        for start, end in spans:
            out += [(line[pos:start], offset + pos), ("", offset + start)]
            pos = end
        out.append((line[pos:], offset + pos))
        return out


# ChiCTR 登记页里纯联络用途的行（和 ClinicalTrials 的 CONTACT_RULE 同一个意思）：申请注册联系人和伦理委员会联系人的
# 姓名、电话、邮件、地址、邮编、传真，申请单位网址。研究负责人、申办单位、实施地点照留。原件保留
_CHICTR_CONTACT = re.compile(
    r"(?:申请注册联系人|伦理委员会联系|申请单位网址|Applicant(?: address)?\s*[：:]"
    r"|Contact (?:Name|Address) of the ethic committee)")

# 药物临床试验登记与信息公示平台（cde_ctr，M56）的正文每个标签一行“**标签**: 值”（fetch/extractors/cde_ctr.py）：申请人联系人，
# 联系人的姓名、座机、手机号、Email、邮政地址、邮编，主要研究者的电话、Email、邮政地址、邮编。研究者姓名、学位、职称、单位名称，
# 各参加机构照留。原件保留
_CTR_CONTACT = re.compile(
    r"\*\*(?:申请人联系人|联系人姓名|联系人座机|联系人手机号|联系人Email|联系人邮政地址|联系人邮编|电话|Email|邮政地址|邮编)\*\*:")

# 登记平台正文里不管填在哪一栏的邮箱、电话：邮箱，手机号（可带 +86），带区号的座机（010-12345678、(010)12345678，可带分机），400/800 电话。
# 只去值，人名、单位名、方案里“受试者留随访联系人”这类句子照留；登记号、日期、方案编号（没有这几种形状）不受影响
_CTR_VALUE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+"
    r"|(?<![\d-])(?:(?:\+?86[-\s]?)?1[3-9]\d{9}|\(0\d{2,3}\)[-－\s]?\d{7,8}(?:[-转]\d{1,5})?"
    r"|0\d{2,3}[-－]\d{7,8}(?:[-转]\d{1,5})?|(?:400|800)[-\s]?\d{3}[-\s]?\d{3,4})(?![\d-])")
_ONLY_LABEL = re.compile(r"\s*(?:\*\*[^*]{1,30}\*\*)?\s*[:：]?\s*|[\s;；,，、。.]*")


# 规矩“联系人姓名、邮箱、电话在清洗时去掉”（不分机构还是个人）：这些来源的正文里，邮箱和电话的值也按登记平台
# 那样只去值、断段（原件保留）。去掉的位置不放占位字：清洗正文的每一段必须是原文里的连续区间，偏移才能逐字回指。
# 公司公告、新闻稿、监管信件里是外国电话写法，另加：带 + 国家码的（+41 61 688 11 11、+1 650-225-1000），
# 和北美 3-3-4 位、香港 (852) 4-4 位的（(650) 225-1000、(650 ) 225-1000、650.225.1000、1-800-438-1985、(852) 2522 1234）。
# T1-01 12-02 18:46 送库抽检补：+ 和国家码之间带空格的（20-F 封面“Tel: + 45 1234 5678”，只认空格、连字符分隔，
# 不认小数点，免得把“+ 1.23456”这类数当电话），国家码后带“(0)”的（+46 (0)8 123 4567），全角括号的区号
# （（010）12345678－123），紧跟“电话 / 传真 / Tel / Telephone / Phone / Fax”标签的整串号码（电话：12345678-123、
# 监督电话：0571- 12345678、Tel：010--12345678、Tel.: + 41 - 61 - 688-1111；只去标签后面那串，标签照留；
# 英文标签要是整词）。
# phirda 另两栏（公众号文章稿末“商务合作 姓名 手机号”）、bioRxiv / medRxiv / PubMed（通讯作者邮箱）也进名单。
# 带公告头的附件（nmpa、cde 的 Word、Excel 附件，clean_stage.attachment_with_parent）也按所属来源去值（contact_source）；
# 不经清洗的附件正文（附件解析层原样）由送库一侧兜底：还带邮箱、电话的不进知识库（store.index_publication）。
CONTACT_VALUE_SOURCES = frozenset({
    "cde_ctr", "chictr", "nmpa", "cde", "fda_crl", "fda_drug_safety", "fda_press", "phirda_policy",
    "phirda_healthcare_reform", "phirda_industry", "phirda_rd", "sec_filings", "sec_8k", "hkex_reports", "roche",
    "rss_press", "biorxiv", "medrxiv", "pubmed", "fda_api_enforcement", "clinicaltrials"})
# 召回记录（fda_api_enforcement，按字段清洗）里企业的电话、邮箱写在 product_description 等字段的标签文字里，按字段
# 去值；批号（code_info，“Lot#: 012-12345678”）和 openFDA 的编号（spl_id 是 UUID）长得像电话，这两个字段不去值。
# 临床登记（clinicaltrials）：简介和各字段正文里的邮箱、电话去值（研究地点联系人另按 CONTACT_RULE 整项去）；
# 登记号、机构研究编号、其他编号也可能长得像电话，不去值。
CONTACT_EXEMPT_FIELDS = ("code_info", "openfda", "trial_id", "organization_study_id", "secondary_ids")
_CONTACT_VALUE = re.compile(
    # 标签后的整串号码：只去命名组 v（_value_span），标签留着；匹配从标签起，比从号码起的写法靠左，先认它
    r"(?:电话|传真|(?<![A-Za-z])(?i:Telephone|Tel|Phone|Fax)(?![A-Za-z]))\.?[ \t]*[：:]?[ \t]*"
    r"(?P<v>[（(]?(?:\+[ \t]?)?\d[\d \t()（）+\-－]{5,}\d)|"
    r"[（(]0\d{2,3}[）)][-－\s]?\d{7,8}(?:[-－转]\d{1,5})?(?![\d-])|"  # 分机号连同全角“－”一起去
    + _CTR_VALUE.pattern
    + r"|(?<![\w+.-])\+\d{1,3}(?:\s?\(0\))?[\s.\-]?\(?\d{1,4}\)?[\s.\-]?\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{2,4})?"
      r"(?![\d-])"
    + r"|(?<![\w+.-])\+ \d{1,3}[ \-]\(?\d{1,4}\)?[ \-]?\d{2,4}[ \-]?\d{2,4}(?:[ \-]?\d{2,4})?(?![\d.-])"
    + r"|(?<![\w.-])(?:1[\s.\-])?(?:\(\s?\d{3}\s?\)\s?|\d{3}[\s.\-])\d{3,4}[\s.\-]\d{4}(?![\d-])")


def has_contact_value(source_id, body):
    """名单内来源的正文里还有没有清洗规则要去的邮箱、电话（逐行看，和清洗同一个正则）；名单外的来源一律 False。
    接口记录里不去值的字段（CONTACT_EXEMPT_FIELDS：批号、openFDA 编号）那几节不看。"""
    if source_id not in CONTACT_VALUE_SOURCES or not body:
        return False
    pattern = _CTR_VALUE if source_id == "cde_ctr" else _CONTACT_VALUE
    exempt = False
    for line in body.splitlines():
        if line.startswith("## "):  # 接口记录“## 字段名”，临床登记“## 中文名 字段名”：看最后一个词
            exempt = (line[3:].split() or [""])[-1].startswith(CONTACT_EXEMPT_FIELDS)
        elif not exempt and pattern.search(line):
            return True
    return False


def strip_contact_values(text_):
    """一段字段正文里的邮箱、电话的值去掉（标签照留）→ (正文, 去掉几处)。接口记录和临床登记用：这两种正文按字段
    （JSON 路径 / 原文整行）定位，不按字符偏移，所以可以就地去值，不用断段。"""
    out, count = [], 0
    for line in text_.split("\n"):
        line, n = _CONTACT_VALUE.subn(_without_value, line)
        out.append(line)
        count += n
    return "\n".join(out), count


def _value_span(m):
    """要去的那一截：带命名组 v 的写法（标签 + 号码）只去号码，其余整段匹配。"""
    return m.span("v") if "v" in m.re.groupindex and m.group("v") is not None else m.span()


def _without_value(m):
    start, end = _value_span(m)
    return m.group(0)[:start - m.start()] + m.group(0)[end - m.start():]


def _ctr_value_pieces(line, offset, pattern=_CTR_VALUE):
    """这一行没有邮箱、电话是 None；否则 [(片, 起点)]：值的位置换成一个空行（和删模板行一样断段），两边的片照留，
    每一片仍是原文里的连续区间。只剩“**标签**:”或标点的片不要。表格行（| 开头）不断行，只把值去掉。"""
    spans = [_value_span(m) for m in pattern.finditer(line)]
    if not spans:
        return None
    if line.lstrip().startswith("|"):
        return [(pattern.sub(_without_value, line), offset)]
    pieces, pos = [], 0
    for start, end in spans:
        pieces += [(line[pos:start], offset + pos), ("", offset + start)]
        pos = end
    pieces.append((line[pos:], offset + pos))
    return [("" if _ONLY_LABEL.fullmatch(piece) else piece, at) for piece, at in pieces]


# 接口站点把一条记录写成“# 标题”加每个字段一行“**字段名**: 值”（fetch/api_fields.py · _record_to_markdown）。这两个来源
# 的正文就是这些字段：每个字段写成一节“## 字段名”，值是 JSON 的还原成文字（字符串列表一项一段，对象逐行），空字段不写
FIELD_RECORD_SOURCES = frozenset({"fda_api_drug_label", "fda_api_enforcement"})
_FIELD_LINE = re.compile(r"\*\*([A-Za-z0-9_.]+)\*\*:(.*)")


def _field_value(raw: str) -> str:
    raw = raw.strip()
    if raw[:1] in "[{":
        try:
            value = json.loads(raw)
        except ValueError:
            return raw
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            return "\n\n".join(_field_text(v) for v in value if v.strip())
        return "\n".join(_readable(value))
    return raw


def _field_text(value: str) -> str:
    """字段里的一项。带 HTML 表格的（说明书的 *_table 字段）按块转写：表题一段，表格写成 Markdown 管道表格。"""
    if "<table" not in value.lower():
        return value.strip()
    return "\n\n".join(block[1] for block in _who_blocks(value))


def _field_contacts(source_id, name, value):
    """名单内来源（召回记录）的字段值去掉邮箱、电话（CONTACT_EXEMPT_FIELDS 除外）→ (值, 去掉几处)。"""
    if source_id not in CONTACT_VALUE_SOURCES or name.startswith(CONTACT_EXEMPT_FIELDS):
        return value, 0
    return strip_contact_values(value)


def clean_field_record(text: str, *, source_id: str | None = None) -> dict:
    """接口记录的 Markdown → “# 标题”加每个字段一节“## 字段名”。每节的 source 是原文里那一行的区间。
    名单内来源（CONTACT_VALUE_SOURCES）的字段值去掉邮箱、电话（标签照留；节按整行定位，不受影响）。"""
    parts, segments, cursor, contacts = [], [], 0, 0
    for line, offset in _lines_with_offsets(text):
        start, end = _content_span(line, offset)
        norm = line.strip()
        if not norm:
            continue
        found = _FIELD_LINE.fullmatch(norm)
        if found:
            value, removed = _field_contacts(source_id, found.group(1), _field_value(found.group(2)))
            contacts += removed
            if not value.strip():
                continue
            block, kind = "## " + found.group(1) + "\n\n" + value, "field"
        else:  # 标题行：召回记录的标题就是产品描述，厂家地址、电话常写在里面
            block, removed = _field_contacts(source_id, "", norm)
            contacts += removed
            kind = "heading" if _HEADING.match(norm) else "paragraph"
        if parts:
            cursor += 2
        segments.append({"start": cursor, "end": cursor + len(block), "kind": kind,
                         "source": {"start": start, "end": end}})
        parts.append(block)
        cursor += len(block)
    body = "\n\n".join(parts)
    warnings = ([] if body else ["no_body"]) + (["excluded_by_rule:" + CONTACT_RULE] if contacts else [])
    return _result(body, segments, detect_language(body), 0, warnings)


class _MarkdownBlocks:
    """The blocks of a Markdown text, line by line: blocks[i] = [kind, [(line, offset), ...]]; removed counts the
    boilerplate lines left out."""

    def __init__(self):
        self.blocks = []
        self.current = None
        self.removed = 0
        self.in_html_table = False

    def flush(self):
        if self.current is not None and self.current[1]:
            self.blocks.append(self.current)
        self.current = None

    def feed(self, line, offset):
        norm = _norm_line(line)
        if self.in_html_table:
            self._html_table_line(line, offset)
        elif not norm:
            self.flush()
        elif _HTML_TABLE_OPEN.match(norm):
            self._html_table_open(line, offset)
        elif norm.startswith("|"):
            self._pipe_table_line(line, offset)
        else:
            self._text_line(line, offset, norm)

    def _html_table_line(self, line, offset):
        self.current[1].append((line, offset))
        if _HTML_TABLE_CLOSE.search(line):
            self.in_html_table = False
            self.flush()

    def _html_table_open(self, line, offset):
        self.flush()
        self.current = ["table", [(line, offset)]]
        if _HTML_TABLE_CLOSE.search(line):
            self.flush()
        else:
            self.in_html_table = True

    def _pipe_table_line(self, line, offset):
        if self.current is None or self.current[0] != "pipe_table":
            self.flush()
            self.current = ["pipe_table", []]
        self.current[1].append((line, offset))

    def _text_line(self, line, offset, norm):
        if self.current is not None and self.current[0] == "pipe_table":
            self.flush()
        if is_boilerplate(norm):
            self.removed += 1
            self.flush()
            return
        if _HEADING.match(norm):
            self.flush()
            self.blocks.append(["heading", [(line, offset)]])
            return
        is_item = bool(_LIST_ITEM.match(norm))
        if self.current is None:
            self.current = ["list" if is_item else "paragraph", []]
        elif self.current[0] == "paragraph" and is_item:
            # 段落后紧跟列表项（无空行）：列表另起一段；列表后的非列表行视为列表项的续行
            self.flush()
            self.current = ["list", []]
        self.current[1].append((line, offset))


def _markdown_segments(blocks):
    """The body (blocks joined by a blank line) and one segment per non-empty block → (body, segments)."""
    parts, segments, cursor = [], [], 0
    for kind, lines in blocks:
        seg_text = "\n".join(n for n in (_norm_line(x) for x, _ in lines) if n)
        if not seg_text:
            continue
        nonblank = [(x, o) for x, o in lines if _norm_line(x)]
        src_start = _content_span(*nonblank[0])[0]
        src_end = _content_span(*nonblank[-1])[1]
        if parts:
            cursor += 2
        segments.append({
            "start": cursor,
            "end": cursor + len(seg_text),
            "kind": "table" if kind == "pipe_table" else kind,
            "source": {"start": src_start, "end": src_end},
        })
        parts.append(seg_text)
        cursor += len(seg_text)
    return "\n\n".join(parts), segments


# ---------------------------------------------------------------- 临床登记

SUMMARY_POINTER = "/protocolSection/descriptionModule/briefSummary"
# 清洗正文是语义完整的规范产物：字段一律完整保留，不按字数截断：截断会丢入组标准、终点，
# 对结果表和地点封顶会丢不良事件、分组、单位、分母、离散度。长度预算只用在索引分片、
# 展示摘要和模型阅读窗口上（store.index_publication 的分片），不用在这里。
# 结构化字段写成可读的逐行文本，不写 JSON 块。
# 唯一不进默认正文的是研究地点联系人里纯联络用途的信息：电话、分机、邮件，以及角色为 CONTACT
# （联络人）的条目（姓名与角色标签）。研究者等其他角色、角色不明的保留姓名与角色。原件保留，按 json_pointer 可读；用到排除规则的
# 产物在 warnings 里记 excluded_by_rule:<规则版本>。
CONTACT_RULE = "datafabric.site_contact_rule.v3"
CONTACT_CHANNELS = ("phone", "phoneExt", "email")


def excluded_contact_field(contact, key):
    """按规则不进正文的联络字段：电话、分机、邮件；角色为 CONTACT 的条目里的姓名和角色标签（整条只剩联络用途）。
    v2：把 CONTACT 条目的角色标签也明确列入排除（v1 实际也不写，但规则里没写明）。
    v3（T1-01，规矩“联系人姓名、邮箱、电话去掉”不分来源）：地点联系人一律是个人联系人，研究负责人等角色的姓名
    也去掉，只留角色；申办方、机构名不在这里，照留。正文里夹的邮箱、电话另按 strip_contact_values 去值。"""
    return key in CONTACT_CHANNELS or key == "name" or (key == "role" and contact.get("role") == "CONTACT")

# 固定阅读顺序：先看状态与终止原因，再看设计、时间、人群与终点，最后是申办方与结果；其余字段按键名排序附后。
REGISTRY_ORDER = [
    "status", "why_stopped", "phase", "study_type", "design_info", "enrollment", "enrollment_type",
    "start_date", "start_date_type", "primary_completion_date", "primary_completion_date_type",
    "completion_date", "completion_date_type", "conditions", "interventions", "arm_groups",
    "primary_outcomes", "secondary_outcomes", "eligibility", "lead_sponsor", "collaborators",
    "has_results", "results_first_posted",
]

# 排在最后、不进知识库的字段（段上标 index=False，store.index_publication.index_body 在第一个这样的段前截住）：
# 研究地点名单和登记结果表。它们一条登记能有几十万字，检索时全是地点名和数字；清洗正文里照样完整保留
REGISTRY_TAIL = ["locations", "results_participant_flow", "results_baseline", "results_outcome_measures",
                 "results_adverse_events"]
# Fabric 自己加的迁入说明，不是来源的字段，不写进正文
_NOT_SOURCE_FIELDS = frozenset({"legacy_migration", "publication_role"})
TITLE_POINTER = "/protocolSection/identificationModule/briefTitle"

# 字段的中文名只用于阅读；不得含空格（每节的标题是“## 字段名 field_key”）。
REGISTRY_LABELS = {
    "trial_id": "登记号",
    "status": "状态",
    "why_stopped": "终止原因",
    "phase": "分期",
    "study_type": "研究类型",
    "design_info": "设计",
    "enrollment": "入组人数",
    "enrollment_type": "入组人数类型",
    "start_date": "开始日期",
    "start_date_type": "开始日期类型",
    "primary_completion_date": "主要完成日期",
    "primary_completion_date_type": "主要完成日期类型",
    "completion_date": "完成日期",
    "completion_date_type": "完成日期类型",
    "conditions": "适应症",
    "interventions": "干预措施",
    "arm_groups": "研究组",
    "primary_outcomes": "主要终点",
    "secondary_outcomes": "次要终点",
    "eligibility": "入选标准",
    "lead_sponsor": "主要申办方",
    "collaborators": "合作方",
    "has_results": "有结果",
    "results_first_posted": "结果首次发布",
    "results_first_posted_type": "结果首次发布类型",
    "organization_study_id": "机构研究编号",
    "secondary_ids": "其他编号",
    "official_title": "正式标题",
    "locations": "研究地点",
    "results_participant_flow": "结果-受试者流程",
    "results_baseline": "结果-基线特征",
    "results_outcome_measures": "结果-终点测量",
    "results_adverse_events": "结果-不良事件",
}
_DEFAULT_LABEL = "其他字段"


def _strings_in(value):
    """收集值里的所有字符串（含 dict 的值），用于语言判断——不把字段名、中文标签算进去。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings_in(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings_in(v)


def _leaf(value):
    return normalize_whitespace(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


def _readable(value, path=""):
    """结构化值 → 可读的逐行文本（确定的顺序）：标量直接写；只含标量的字典写成一行“键: 值; 键: 值”；
    只含标量的列表写成一行，用“; ”分隔；含结构的列表逐项展开，项前标 [序号]；更深的嵌套用“上级.键”写路径。
    空值不写。"""
    if isinstance(value, dict):
        yield from _readable_dict(value, path)
    elif isinstance(value, list):
        yield from _readable_list(value, path)
    elif not _empty(value):
        yield (path + ": " if path else "") + _leaf(value)


def _readable_dict(value, path):
    items = sorted((k, v) for k, v in value.items() if not _empty(v))
    flat = [(k, v) for k, v in items if not isinstance(v, (dict, list))]
    if flat:  # 标量字段同一行，嵌套的字段随后逐个展开
        yield (path + " " if path else "") + "; ".join(k + ": " + _leaf(v) for k, v in flat)
    for k, v in items:
        if isinstance(v, (dict, list)):
            yield from _readable(v, path + "." + k if path else k)


def _readable_list(value, path):
    values = [v for v in value if not _empty(v)]
    if all(not isinstance(v, (dict, list)) for v in values):
        if values:
            yield (path + ": " if path else "") + "; ".join(_leaf(v) for v in values)
        return
    for i, v in enumerate(values, 1):
        yield from _readable(v, path + "[" + str(i) + "]")


def _site(site):
    """一个研究地点（全部字段），联系人按 CONTACT_RULE 去掉纯联络信息 → (地点, 去掉的字段数)。"""
    if not isinstance(site.get("contacts"), list):
        return site, 0
    contacts, removed = [], 0
    for contact in site["contacts"]:
        if not isinstance(contact, dict):
            contacts.append(contact)
            continue
        kept = {k: v for k, v in contact.items() if not excluded_contact_field(contact, k)}
        removed += len(contact) - len(kept)
        if kept:
            contacts.append(kept)
    return {**site, "contacts": contacts}, removed


def _locations(value):
    """研究地点：先写一行全部国家及各自地点数（由地点名单算出的汇总，便于按国家检索），再逐个地点写全部字段
    （联系人按 CONTACT_RULE）→ (渲染用的值, 按规则去掉的字段数)。"""
    if not isinstance(value, list):
        return value, 0
    sites, removed = [], 0
    for site in value:
        if isinstance(site, dict):
            site, n = _site(site)
            sites.append(site)
            removed += n
    countries = {}
    for site in sites:
        if site.get("country"):
            countries[site["country"]] = countries.get(site["country"], 0) + 1
    ranked = sorted(countries.items(), key=lambda item: (-item[1], item[0]))
    return {"countries": ["%s (%d)" % item for item in ranked], "sites": sites}, removed


def _render_field(key, value):
    """一个字段的正文（完整，不截断）：标量或只有一行就写在“字段名 field_key: ”后面；多行另起，逐行写。
    → (正文, 按规则去掉的字段数)。"""
    value, removed = _locations(value) if key == "locations" else (value, 0)
    lines = list(_readable(value))
    if not lines:
        return "", removed
    return (lines[0] if len(lines) == 1 else "\n" + "\n".join(lines)), removed


def _registry_order(facts):
    """写哪些字段、什么顺序：固定阅读顺序在前，其余按键名，地点和结果表（REGISTRY_TAIL）最后；None 和迁入说明不写。"""
    present = [k for k, v in facts.items() if v is not None and k not in _NOT_SOURCE_FIELDS]
    ordered = [k for k in REGISTRY_ORDER if k in present]
    ordered += sorted(k for k in present if k not in REGISTRY_ORDER and k not in REGISTRY_TAIL)
    return ordered + [k for k in REGISTRY_TAIL if k in present]


def clean_registry(facts: dict, locators: dict, *, summary: str | None = None, title: str | None = None) -> dict:
    """临床登记（ClinicalTrials.gov）已投影的字段 → 逐字段的正文（Markdown）。

    “# 标题”、简介，然后每个存在的字段一节：“## 字段名 field_key”，下面是值（结构化的值写成可读的逐行文本，
    见 _readable，不写 JSON）。值为 None 视同字段缺失，直接不写（不写 0 / null）。
    字段一律完整保留，不截断；只有研究地点联系人里纯联络用途的信息不进正文（CONTACT_RULE），
    用到时 warnings 记 excluded_by_rule:<规则版本>。研究地点和结果表排在最后（REGISTRY_TAIL），段上标 index=False。
    """
    facts = facts or {}
    locators = locators or {}
    warnings = []
    parts, segments, cursor = [], [], 0
    lang_texts = []

    def add(line, kind, pointer, **marks):
        nonlocal cursor
        if parts:
            cursor += 2
        segments.append({"start": cursor, "end": cursor + len(line), "kind": kind,
                         "source": {"json_pointer": pointer}, **marks})
        parts.append(line)
        cursor += len(line)

    if isinstance(title, str) and title.strip():
        add("# " + normalize_whitespace(title), "heading", TITLE_POINTER)
    summary_text = normalize_whitespace(summary) if isinstance(summary, str) else ""
    summary_text, contacts = strip_contact_values(summary_text)
    if contacts:
        warnings.append("excluded_by_rule:" + CONTACT_RULE)
    if summary_text:
        add(summary_text, "paragraph", SUMMARY_POINTER)
        lang_texts.append(summary_text)
    else:
        warnings.append("summary_missing")

    for key in _registry_order(facts):
        value = facts[key]
        rendered, removed = _render_field(key, value)
        # 地点和结果表不进知识库（地点联系人已整项按规则去，结果表全是数）；编号字段可能长得像电话：这些不套去值正则
        if key not in REGISTRY_TAIL and key not in CONTACT_EXEMPT_FIELDS:
            rendered, found = strip_contact_values(rendered)
            removed += found
        if removed and "excluded_by_rule:" + CONTACT_RULE not in warnings:
            warnings.append("excluded_by_rule:" + CONTACT_RULE)
        if not rendered.strip():
            continue
        locator = locators.get(key)
        pointer = locator.get("json_pointer") if isinstance(locator, dict) else None
        add("## " + REGISTRY_LABELS.get(key, _DEFAULT_LABEL) + " " + key + "\n\n" + rendered.lstrip("\n"), "field",
            pointer, **({"index": False} if key in REGISTRY_TAIL else {}))
        lang_texts.extend(_strings_in(value))

    body = "\n\n".join(parts)
    if not body:
        warnings.append("no_body")
    return _result(body, segments, detect_language("\n".join(lang_texts)), 0, warnings)


# ---------------------------------------------------------------- 文献

# Europe PMC 的标题/摘要里常见的简单 HTML。去掉标签、保留标签内的文字：
# - 行内标签（i/b/em/strong/u/sup/sub/span/sc/small）直接去掉，不加空格，避免把一个词拆开；
# - 块级标签（p/br/h1-h6/div/li）替换为一个空格，避免“BACKGROUND</h4>Patients”粘成一个词；随后空白规范化。
# 只认白名单里的标签名，“p < 0.05”“ALT>3×ULN”这类比较符号不会被当成标签。
# 上下标不能直接去标签：“10<sup>-3</sup>”变成“10-3”、“IC<sub>50</sub>”变成“IC50”会改含义。
# 成对的 sup 写成 ^(…)，sub/inf 写成 _(…)；括号总是加上，“10^(-3)”不会和“10^-3 M”的读法混淆。
# 不成对的（缺闭合、嵌套被截断）记 html_sup_sub_unpaired，提醒下游回看原件。
_INLINE_TAG = re.compile(r"(?i)</?(?:i|b|em|strong|u|sup|sub|span|sc|small|inf)(?:\s[^<>]*)?/?>")
_BLOCK_TAG = re.compile(r"(?i)</?(?:p|br|h[1-6]|div|li|ul|ol)(?:\s[^<>]*)?/?>")
_SCRIPT = re.compile(r"(?is)<(sup|sub|inf)(?:\s[^<>]*)?>(.*?)</\1\s*>")
_SCRIPT_TAG = re.compile(r"(?i)</?(?:sup|sub|inf)\b")


def _mark_scripts(text: str) -> str:
    def mark(m):
        inner = normalize_whitespace(_INLINE_TAG.sub("", _BLOCK_TAG.sub(" ", m.group(2))))
        if not inner:
            return ""
        return ("^(" if m.group(1).lower() == "sup" else "_(") + inner + ")"

    return _SCRIPT.sub(mark, text)


def scripts_unpaired(text: str) -> bool:
    """成对替换之后仍留有 sup/sub/inf 标签：不成对或嵌套，替换结果不可靠。"""
    return bool(_SCRIPT_TAG.search(_mark_scripts(text)))


def strip_simple_html(text: str) -> str:
    """上下标写成 ^(…)/_(…)；再去掉白名单内的其他简单 HTML 标签、保留其中文字；不解码实体（&lt; 等原样保留）。"""
    return _INLINE_TAG.sub("", _BLOCK_TAG.sub(" ", _mark_scripts(text)))


def _escape_pointer(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _string_spans(raw: str) -> dict:
    """遍历 JSON 原文，记录每个字符串值的 JSON pointer → 字面量在原文中的 [start, end)（不含两侧引号）。

    做法：自己走一遍 JSON 结构，字符串用 json.decoder.scanstring 解析（它返回闭合引号之后的位置），
    数字/true/false/null 交给 JSONDecoder.raw_decode 跳过。只在 json.loads 已成功后调用，所以不再校验语法。
    重复键与 json.loads 一样以最后一次为准。
    """
    spans = {}
    decoder = json.JSONDecoder()
    n = len(raw)

    def skip_ws(i):
        while i < n and raw[i] in " \t\n\r":
            i += 1
        return i

    def value(i, pointer):
        i = skip_ws(i)
        char = raw[i]
        if char == '"':
            _, end = scanstring(raw, i + 1, True)
            spans[pointer] = (i + 1, end - 1)
            return end
        if char == "{":
            i = skip_ws(i + 1)
            if raw[i] == "}":
                return i + 1
            while True:
                key, i = scanstring(raw, i + 1, True)
                i = skip_ws(i) + 1  # 跳过冒号
                i = skip_ws(value(i, pointer + "/" + _escape_pointer(key)))
                if raw[i] == "}":
                    return i + 1
                i = skip_ws(i + 1)  # 跳过逗号，落到下一个键的引号
        if char == "[":
            i = skip_ws(i + 1)
            if raw[i] == "]":
                return i + 1
            index = 0
            while True:
                i = skip_ws(value(i, pointer + "/" + str(index)))
                index += 1
                if raw[i] == "]":
                    return i + 1
                i += 1
        _, end = decoder.raw_decode(raw, i)
        return end

    value(0, "")
    return spans


def clean_literature(raw_json: str) -> dict:
    """Europe PMC core 记录原件（JSON 字符串）→ 标题 + 摘要。

    只取顶层 /title 与 /abstractText（作者列表等嵌套对象里的同名键不算）。标题与摘要之间空一行。
    source 的 start/end 指向原始 JSON 里该字符串字面量去掉两侧引号后的区间：raw[start-1:end+1] 是完整字面量，
    json.loads 它即得原值；再做 strip_simple_html + normalize_whitespace 即得段文本。
    没有摘要 → no_abstract，正文只有标题；没有标题 → no_title；都没有 → 空正文 + no_body；不拿 id 等字段补位。
    """
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return _result("", [], "unknown", 0, ["invalid_json", "no_body"])
    if not isinstance(data, dict):
        return _result("", [], "unknown", 0, ["not_a_record", "no_body"])
    spans = _string_spans(raw_json)

    warnings = []
    pieces = []
    for key, kind in (("title", "title"), ("abstractText", "abstract")):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        cleaned = normalize_whitespace(strip_simple_html(value))
        if not cleaned:
            continue
        if scripts_unpaired(value) and "html_sup_sub_unpaired" not in warnings:
            warnings.append("html_sup_sub_unpaired")
        start, end = spans["/" + key]
        pieces.append((cleaned, kind, {"start": start, "end": end, "json_pointer": "/" + key}))

    kinds = [p[1] for p in pieces]
    if "abstract" not in kinds:
        warnings.append("no_abstract")
    if "title" not in kinds:
        warnings.append("no_title")

    parts, segments, cursor = [], [], 0
    for cleaned, kind, source in pieces:
        if parts:
            cursor += 2
        segments.append({"start": cursor, "end": cursor + len(cleaned), "kind": kind, "source": source})
        parts.append(cleaned)
        cursor += len(cleaned)
    body = "\n\n".join(parts)
    if not body:
        warnings.append("no_body")
    return _result(body, segments, detect_language(body), 0, warnings)


# ---------------------------------------------------------------- WHO 疫情通报（v12）

# v11 读的是采集投影的 clean_text：标题是普通首行，各节 HTML 由 get_text 压平，<table> 的单元格被拼成一串，
# 行列关系丢失（S18 mpox 的 /Overview）。v12 直接从原件 JSON 清洗：标题写成一级 markdown 标题；各节按 HTML
# 的块写出（段落、列表项、标题），<table> 写成 markdown 管道表格（表头行 + 分隔行 + 数据行），表题在表前单独
# 一段。节的取舍与投影相同（WHO_SECTIONS），不新增也不删内容；不在任何块里的文字照样成段，不丢。
# 转换后的文字不是原件字符串的子串，所以每段的 source 是原件 JSON pointer 加该节内的块序号，不是字符偏移。
WHO_SECTIONS = ("Summary", "Overview", "Epidemiology", "Response", "Advice", "Assessment")
_INLINE_TAGS = {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "font", "i", "kbd", "mark",
                "q", "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "wbr", "br", "img"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _who_text(node) -> str:
    return normalize_whitespace(node.get_text(" ", strip=True)).replace("\n", " ")


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _span(cell, name):
    try:
        return max(1, min(int(cell.get(name) or 1), 50))
    except (TypeError, ValueError):
        return 1


def _who_table(table) -> tuple[str | None, str, int]:
    """(表题或 None, markdown 管道表格, 占位格数)。单元格按真实网格排：rowspan 从上一行延续下来的格子、
    colspan 向右展开的格子都写成空占位格，所以每个值留在它自己的列（只保住词序不够，
    数字不能错到别的指标列）。占位格不重复文字，也不编；数量随段一起记下，下游知道表里有合并格。"""
    caption = table.find("caption")
    caption_text = _who_text(caption) if caption else None
    rows, carry, placeholders = [], {}, 0  # carry: column -> rows still spanned from above
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue  # 嵌套表格的行属于里面那张表（它在单元格文字里，不丢）
        row, col = [], 0
        cells = iter(tr.find_all(["th", "td"], recursive=False))

        def held(c):
            nonlocal placeholders
            if c in carry:
                carry[c] -= 1
                if not carry[c]:
                    del carry[c]
                placeholders += 1
                return True
            return False

        for cell in cells:
            while held(col):
                row.append("")
                col += 1
            colspan, rowspan = _span(cell, "colspan"), _span(cell, "rowspan")
            for k in range(colspan):
                row.append(_cell(_who_text(cell)) if k == 0 else "")
                placeholders += k > 0
                if rowspan > 1:
                    carry[col] = rowspan - 1
                col += 1
        while any(c >= col for c in carry):  # spans from above to the right of this row's own cells
            held(col)  # a spanned column counts its placeholder; any other column here is padding
            row.append("")
            col += 1
        if row:
            rows.append(row)
    if not rows:
        return caption_text, "", 0
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return caption_text, "\n".join(lines), placeholders


def _who_blocks(html: str):
    """一节 HTML 的块，按文档顺序：[(kind, text)]，kind 为 heading / paragraph / list / table。"""
    from bs4 import BeautifulSoup, Comment, NavigableString

    reader = _WhoBlockReader(Comment, NavigableString)
    reader.walk(BeautifulSoup(html, "html.parser"))
    reader.flush()
    return reader.out


def _who_text_block(kind, text, prefix=""):
    return [(kind, prefix + text)] if text else []


def _who_list_blocks(child):
    out = []
    for li in child.find_all("li", recursive=False):
        out += _who_text_block("list", _who_text(li), "- ")
    rest = [c for c in child.children if getattr(c, "name", None) != "li"]
    for c in rest:  # 列表里不在 <li> 中的文字也不丢
        text = c.get_text(" ", strip=True) if hasattr(c, "get_text") else str(c).strip()
        if text:
            out.append(("paragraph", normalize_whitespace(text).replace("\n", " ")))
    return out


def _who_table_blocks(child):
    if child.find("table") is not None:
        # 嵌套表格：行列关系没有可靠的展开方式，不冒充结构化表格；可读文字整块保留（含表题）
        return _who_text_block("table_degraded", _who_text(child))
    caption, table, placeholders = _who_table(child)
    out = []
    if caption:
        out.append(("paragraph", caption))
    if table:
        out.append(("table", table, placeholders))
    return out


def _who_element_blocks(child):
    """The blocks of one block-level element; None for a container, which is read block by block
    (div / section / blockquote / figure / unknown: a table inside a figure is still a table)."""
    name = child.name
    if name in _HEADING_TAGS:
        return _who_text_block("heading", _who_text(child), "#" * max(2, int(name[1])) + " ")
    if name in ("p", "figcaption"):
        return _who_text_block("paragraph", _who_text(child))
    if name in ("ul", "ol"):
        return _who_list_blocks(child)
    if name == "li":
        return _who_text_block("list", _who_text(child), "- ")
    if name == "table":
        return _who_table_blocks(child)
    return None


class _WhoBlockReader:
    """Walks one section's HTML in document order; inline text between blocks becomes a paragraph."""

    def __init__(self, comment_type, string_type):
        self.comment_type, self.string_type = comment_type, string_type
        self.out, self.inline = [], []

    def flush(self):
        text = normalize_whitespace(" ".join(self.inline)).replace("\n", " ")
        self.inline.clear()
        if text:
            self.out.append(("paragraph", text))

    def walk(self, node):
        for child in node.children:
            if isinstance(child, self.comment_type):
                continue
            if isinstance(child, self.string_type):
                if child.strip():
                    self.inline.append(str(child))
                continue
            if child.name in _INLINE_TAGS:
                text = child.get_text(" ", strip=True)
                if text:
                    self.inline.append(text)
                continue
            self.flush()
            blocks = _who_element_blocks(child)
            if blocks is None:
                self.walk(child)
            else:
                self.out.extend(blocks)


def clean_who(raw_json: str) -> dict:
    """WHO DON 原件（JSON 字符串）→ 正文：一级标题 + 各节的块。每段 source = {json_pointer, block}。

    不编造：缺标题记 no_title，没有任何正文记 no_body；节不是字符串的记 section_not_text 并跳过该节。
    """
    data = json.loads(raw_json)
    parts, segments, cursor, warnings = [], [], 0, []

    def add(text, kind, pointer, block, placeholders=0):
        nonlocal cursor
        if parts:
            cursor += 2
        segments.append({"start": cursor, "end": cursor + len(text), "kind": kind,
                         "source": {"json_pointer": pointer, "within": "raw", "block": block}})
        if placeholders:
            segments[-1]["placeholder_cells"] = placeholders  # empty cells standing for merged (spanned) ones
        parts.append(text)
        cursor += len(text)

    title = normalize_whitespace(data.get("Title") or "").replace("\n", " ") if isinstance(data.get("Title"), str) \
        else ""
    if title:
        add("# " + title, "heading", "/Title", 0)
    else:
        warnings.append("no_title")
    for key in WHO_SECTIONS:
        value = data.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            warnings.append("section_not_text:" + key)
            continue
        for i, (kind, text, *extra) in enumerate(_who_blocks(value)):
            add(text, kind, "/" + key, i, *extra)
    body = "\n\n".join(parts)
    if len(parts) <= (1 if title else 0):
        warnings.append("no_body")
    if any(s["kind"] == "table_degraded" for s in segments):
        warnings.append("nested_table_degraded")
    return _result(body, segments, detect_language(body), 0, warnings)
