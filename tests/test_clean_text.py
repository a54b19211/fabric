"""加工层正文清洗（clean.clean_text）：只删模板/导航整行、只规范空白；
否定、单位、限定词、更正声明一个字都不能丢；每段都能回指原件（字符偏移或 JSON pointer）；
没有正文就如实说没有，不补写。纯函数，不联网、不碰库。"""

import json

import pytest

from clean import clean_text as ct

KEY_TERMS_ZH = ("【更正】未见明显肝毒性（ALT 升高 ≥3×ULN 的发生率 2.1%），剂量 10 mg/kg，"
                "约 30% 疑似无显著获益，不推荐。")
KEY_TERMS_EN = ("Corrected: no significant difference (p = 0.21); not retracted; 5 μg/mL; "
                "≥ 18 years; approximately 12% suspected.")
MUST_SURVIVE = ["未见", "不推荐", "无显著", "mg/kg", "%", "≥", "约", "疑似", "【更正】", "2.1%", "≥3×ULN",
                "no significant", "not retracted", "μg/mL", "Corrected", "p = 0.21"]


def must_survive(text):
    for term in MUST_SURVIVE:
        if term in KEY_TERMS_ZH or term in KEY_TERMS_EN:
            assert term in text, term


def assert_shape(out):
    assert out["processor_version"] == ct.PROCESSOR_VERSION == ct.PROCESSOR_VERSION
    assert set(out) == {"processor_version", "text", "segments", "language", "removed_lines", "warnings"}
    for seg in out["segments"]:
        assert 0 <= seg["start"] < seg["end"] <= len(out["text"])
    # 段与段之间只隔分隔符，不会有漏掉或重叠的正文
    assert [s["start"] for s in out["segments"]] == sorted(s["start"] for s in out["segments"])


def seg_text(out, seg):
    return out["text"][seg["start"]:seg["end"]]


# ---------------------------------------------------------------- markdown

PAGE = """首页 > 新闻中心 > 药品监管
【字体：大 中 小】  打印本页   关闭窗口

# 关于某药品说明书的更正公告

【更正】原公告中　“剂量 10  mg/kg”\t应为“剂量 5 mg/kg”。
未见明显肝毒性（ALT 升高 ≥3×ULN 的发生率 2.1%），约 30% 疑似无显著获益，不推荐。
扫一扫在手机打开当前页

- 不良反应 发生率 ≥ 1%
- 撤回 原第 3 条

| 指标 | 结果 |
|---|---|
| ALT | 未见升高 |

<table>
<tr><td>首页</td><td>打印本页</td></tr>

<tr><td>剂量</td><td>10 mg/kg</td></tr>
</table>

请返回首页查看原公告全文，本页不再更新。
""" + KEY_TERMS_EN + """

分享到：微信 微博
上一篇：关于某某的通知
下一篇：无
— 3 —
Skip to main content
This site uses cookies. Accept all cookies
"""


def test_markdown_shape_and_key_terms_survive():
    out = ct.clean_markdown(PAGE, source_id="nmpa")
    assert_shape(out)
    must_survive(out["text"])
    assert "【更正】原公告中 “剂量 10 mg/kg” 应为“剂量 5 mg/kg”。" in out["text"]
    assert out["warnings"] == []


def test_markdown_boilerplate_removed_but_content_mentioning_template_words_kept():
    out = ct.clean_markdown(PAGE)
    text = out["text"]
    for junk in ["首页 > 新闻中心", "【字体", "扫一扫", "分享到", "上一篇", "下一篇", "— 3 —",
                 "Skip to main content", "Accept all cookies"]:
        assert junk not in text, junk
    assert "请返回首页查看原公告全文，本页不再更新。" in text
    assert out["removed_lines"] == 9


@pytest.mark.parametrize("line", [
    "首页 > 政务公开 > 通知公告", "首页>新闻", "当前位置：首页 > 公告", "打印本页", "【打印本页】",
    "关闭窗口",
    "[关闭窗口]", "分享到：", "分享到： 微信 QQ空间", "【字体：大 中 小】", "字体：[大] [中] [小]",
    "扫一扫在手机打开当前页", "上一篇：无", "下一篇: 关于X的公告", "Skip to main content", "— 3 —", "- 12 -",
    "第 3 页 共 10 页", "We use cookies to improve your experience. Accept", "Cookie Settings",
])
def test_each_boilerplate_line_alone_is_dropped(line):
    out = ct.clean_markdown(line + "\n\n正文：未见异常。")
    assert out["text"] == "正文：未见异常。", line
    assert out["removed_lines"] == 1


@pytest.mark.parametrize("line", [
    "首页 > 新闻 发布了不良反应通报，未见死亡病例。",
    "患者自行打印本页并关闭窗口后离开，未见不适。",
    "上一篇研究显示无显著差异。",
    "Cookie-cutter dosing (10 mg/kg) was not used.",
    "- 3 例患者出现 ≥2 级不良事件",
    "3",
])
def test_content_lines_with_template_words_are_kept(line):
    out = ct.clean_markdown(line)
    assert out["text"] == line
    assert out["removed_lines"] == 0


def test_markdown_offsets_round_trip():
    out = ct.clean_markdown(PAGE)
    assert out["segments"]
    for seg in out["segments"]:
        src = seg["source"]
        assert ct.normalize_whitespace(PAGE[src["start"]:src["end"]]) == seg_text(out, seg)


def test_markdown_offsets_round_trip_with_crlf():
    raw = "打印本页\r\n# 标题\r\n\r\n第一行　不良\r\n第二行  无显著\r\n"
    out = ct.clean_markdown(raw)
    assert out["text"] == "# 标题\n\n第一行 不良\n第二行 无显著"
    for seg in out["segments"]:
        src = seg["source"]
        assert ct.normalize_whitespace(raw[src["start"]:src["end"]]) == seg_text(out, seg)


def test_markdown_kinds_and_tables_not_split():
    out = ct.clean_markdown(PAGE)
    kinds = [s["kind"] for s in out["segments"]]
    assert kinds == ["heading", "paragraph", "list", "table", "table", "paragraph"]
    pipe, html = [seg_text(out, s) for s in out["segments"] if s["kind"] == "table"]
    assert pipe == "| 指标 | 结果 |\n|---|---|\n| ALT | 未见升高 |"
    # HTML 表格里有空行、还有“首页”“打印本页”单元格：整块保留，不切开也不删行
    assert html.startswith("<table>") and html.endswith("</table>")
    assert "<tr><td>首页</td><td>打印本页</td></tr>" in html and "10 mg/kg" in html


def test_markdown_boilerplate_line_inside_block_splits_segment_but_keeps_content():
    raw = "第一段 未见异常\n打印本页\n第二行 不推荐"
    out = ct.clean_markdown(raw)
    assert out["removed_lines"] == 1
    assert out["text"] == "第一段 未见异常\n\n第二行 不推荐"
    for seg in out["segments"]:
        src = seg["source"]
        assert ct.normalize_whitespace(raw[src["start"]:src["end"]]) == seg_text(out, seg)


def test_markdown_heading_directly_followed_by_paragraph():
    out = ct.clean_markdown("## 结果\n未见明显肝毒性。")
    assert [(s["kind"], seg_text(out, s)) for s in out["segments"]] == [
        ("heading", "## 结果"), ("paragraph", "未见明显肝毒性。")]


def test_markdown_does_not_change_other_characters():
    raw = "ＡＢＣ（全角）“引号” Ｐ＜0.05，CamelCase ＴＮＦ-α"
    assert ct.clean_markdown(raw)["text"] == raw


@pytest.mark.parametrize("raw", ["", "   \n　\n", "首页 > 公告\n打印本页\n关闭窗口\n— 2 —"])
def test_markdown_no_body(raw):
    out = ct.clean_markdown(raw)
    assert out["text"] == "" and out["segments"] == []
    assert out["warnings"] == ["no_body"]
    assert out["language"] == "unknown"


# ---------------------------------------------------------------- language

def test_language_detection():
    assert ct.detect_language(KEY_TERMS_ZH) == "zh"
    assert ct.detect_language(KEY_TERMS_EN) == "en"
    both = KEY_TERMS_ZH + "\n" + KEY_TERMS_EN + " The primary endpoint was not met."
    assert ct.detect_language(both) == "mixed"
    assert ct.detect_language("") == "unknown"
    assert ct.detect_language("— 3 — 12.5% ≥ 3") == "unknown"
    assert ct.clean_markdown(KEY_TERMS_ZH)["language"] == "zh"
    assert ct.clean_markdown(KEY_TERMS_EN)["language"] == "en"


# ---------------------------------------------------------------- registry

FACTS = {
    "completion_date": "2027-12",
    "status": "TERMINATED",
    "zz_extra": {"b": 2, "a": "不"},
    "phase": ["PHASE2", "PHASE3"],
    "why_stopped": "未见疗效，申办方撤回",
    "eligibility": {"eligibilityCriteria": "年龄 ≥18 岁；ALT 不超过 3×ULN；无显著心脏病史", "sex": "ALL"},
    "enrollment": 120,
    "trial_id": "NCT01234567",
    "has_results": False,
    "interventions": [{"name": "Drug X", "description": "10 mg/kg IV q3w"}],
}
LOCATORS = {k: {"json_pointer": "/p/" + k} for k in FACTS if k != "zz_extra"}


def test_registry_order_format_and_pointers():
    out = ct.clean_registry(FACTS, LOCATORS, summary="Corrected: no significant difference (p = 0.21).",
                            title="Drug X in Y")
    assert_shape(out)
    segs = out["segments"]
    assert seg_text(out, segs[0]) == "# Drug X in Y" and segs[0]["kind"] == "heading"
    assert segs[1]["kind"] == "paragraph"
    assert segs[1]["source"] == {"json_pointer": "/protocolSection/descriptionModule/briefSummary"}
    assert seg_text(out, segs[1]) == "Corrected: no significant difference (p = 0.21)."
    segs = segs[1:]
    # v13：每个字段一节，“## 字段名 field_key”，值在下面
    keys = [seg_text(out, s).split("\n", 1)[0].split(" ")[2] for s in segs[1:]]
    assert keys == ["status", "why_stopped", "phase", "enrollment", "completion_date", "interventions",
                    "eligibility", "has_results", "trial_id", "zz_extra"]
    assert all(s["kind"] == "field" for s in segs[1:])
    blocks = out["text"].split("\n\n")
    assert blocks[2:4] == ["## 状态 status", "TERMINATED"]
    assert "## 分期 phase\n\nPHASE2; PHASE3" in out["text"]
    assert "## 干预措施 interventions\n\n[1] description: 10 mg/kg IV q3w; name: Drug X" in out["text"]
    assert out["text"].endswith("## 其他字段 zz_extra\n\na: 不; b: 2")
    assert '{"' not in out["text"] and '":' not in out["text"]  # v7：不写 JSON
    assert segs[1]["source"] == {"json_pointer": "/p/status"}
    assert segs[-1]["source"] == {"json_pointer": None}
    for term in ["未见疗效", "撤回", "≥18", "不超过", "无显著", "mg/kg", "no significant", "Corrected"]:
        assert term in out["text"], term
    assert out["warnings"] == [] and out["removed_lines"] == 0


def test_registry_missing_fields_not_invented_and_summary_missing():
    out = ct.clean_registry({"status": "RECRUITING", "why_stopped": None}, {})
    assert out["text"] == "## 状态 status\n\nRECRUITING"
    assert "why_stopped" not in out["text"] and "null" not in out["text"]
    assert "enrollment" not in out["text"]
    assert out["warnings"] == ["summary_missing"]
    assert out["segments"][0]["source"] == {"json_pointer": None}


def test_registry_long_fields_are_kept_whole_for_search():
    """v2：入组标准等长字段完整保留（v1 的 4000 字截断在真实 CT 上截掉了 1796/4496 个版本的关键内容）。"""
    long = "未见异常；" * 1000
    out = ct.clean_registry({"eligibility": long}, {"eligibility": {"json_pointer": "/e"}}, summary="s")
    assert long in out["text"] and out["warnings"] == []


def test_registry_very_long_value_is_still_kept_whole():
    """清洗层不截断（Codex 448）：长度预算只用在索引分片、展示摘要和模型阅读窗口上。"""
    long = "未见异常；" * 50000
    out = ct.clean_registry({"eligibility": long}, {"eligibility": {"json_pointer": "/e"}}, summary="s")
    assert seg_text(out, out["segments"][1]) == "## 入选标准 eligibility\n\n" + long
    assert out["warnings"] == []


def test_registry_v9_renders_structure_readably_and_keeps_every_value():
    """v9：结构化字段写成可读行，不写 JSON，不截断；结果表的分组、数值、单位、离散度全部保留。"""
    events = {"eventGroups": [{"id": "EG%03d" % i, "title": "Arm %d" % i, "seriousNumAffected": i} for i in range(500)]}
    measures = [{"title": "Overall survival", "unitOfMeasure": "months", "dispersionType": "95% Confidence Interval",
                 "classes": [{"categories": [{"measurements": [
                     {"groupId": "OG000", "value": "14.2", "lowerLimit": "11.8", "upperLimit": "16.9"}]}]}],
                 "denoms": [{"counts": [{"groupId": "OG000", "value": "355"}], "units": "Participants"}]}]
    outcomes = [{"measure": "Overall survival", "timeFrame": "up to 5 years", "description": "OS per RECIST"}]
    people = [{"name": "Ms Contact", "role": "CONTACT", "phone": "+86-10-0000", "email": "c@example.org"},
              {"name": "Dr Lead", "role": "PRINCIPAL_INVESTIGATOR", "email": "lead@example.org"},
              {"name": "Dr Unknown", "phone": "+86-10-1111"}]
    sites = [{"facility": "Site %d" % i, "city": "Beijing", "country": "China", "status": "RECRUITING",
              "geoPoint": {"lat": 39.9, "lon": 116.4}, "contacts": people}
             for i in range(3)] + [{"facility": "Site US", "city": "Boston", "country": "United States"}]
    out = ct.clean_registry({"results_adverse_events": events, "results_outcome_measures": measures,
                             "primary_outcomes": outcomes, "locations": sites},
                            {"results_adverse_events": {"json_pointer": "/resultsSection/adverseEventsModule"}},
                            summary="s")
    text = out["text"]
    assert ("## 主要终点 primary_outcomes\n\n[1] description: OS per RECIST; measure: Overall survival; "
            "timeFrame: up to 5 years") in text
    # 地点：先写全部国家及地点数，再逐个地点写全部字段；联系人只去掉纯联络信息（Codex 451）：电话、邮件、
    # 联络人（CONTACT）的姓名。研究者、角色不明的姓名和角色保留
    assert ("## 研究地点 locations\n\ncountries: China (3); United States (1)\n"
            "sites[1] city: Beijing; country: China; facility: Site 0; status: RECRUITING\n"
            "sites[1].contacts[1] name: Dr Lead; role: PRINCIPAL_INVESTIGATOR\n"
            "sites[1].contacts[2] name: Dr Unknown\n"
            "sites[1].geoPoint lat: 39.9; lon: 116.4") in text
    for gone in ("Ms Contact", "c@example.org", "lead@example.org", "+86-10"):
        assert gone not in text, gone
    block = seg_text(out, next(s for s in out["segments"]
                               if s["source"]["json_pointer"] == "/resultsSection/adverseEventsModule"))
    assert block.startswith("## 结果-不良事件 results_adverse_events\n\neventGroups[1] id: EG000; seriousNumAffected: 0")
    # v13：地点和结果表排在最后、标 index=False（不进知识库），其余字段在它们前面
    tail = [s.get("index") is False for s in out["segments"]]
    assert tail == [False, False, True, True, True]
    assert "eventGroups[500] id: EG499; seriousNumAffected: 499; title: Arm 499" in block  # 一条不少
    for value in ("14.2", "11.8", "16.9", "months", "95% Confidence Interval", "355", "Participants", "OG000"):
        assert value in text, value
    assert out["warnings"] == ["excluded_by_rule:" + ct.CONTACT_RULE] and '{"' not in text


def test_registry_empty():
    out = ct.clean_registry({}, {})
    assert out["text"] == "" and out["segments"] == []
    assert out["warnings"] == ["summary_missing", "no_body"]


def test_field_record_writes_one_heading_per_field_and_leaves_empty_fields_out():
    """v13：openFDA 接口记录（“**字段**: 值”一行一个）→ 每个字段一节“## 字段名”；JSON 值还原成文字，空字段不写。"""
    md = ('# Drug A\n\n**indications_and_usage**: ["1 INDICATIONS Drug A is for X.", "1.1 Limits"]\n'
          '**openfda**: {"brand_name": ["Drug A"], "route": ["ORAL"]}\n**address_2**: \n**empty**: {}\n**status**: Ongoing')
    out = ct.clean_markdown(md, source_id="fda_api_drug_label")
    assert_shape(out)
    assert out["text"] == ("# Drug A\n\n## indications_and_usage\n\n1 INDICATIONS Drug A is for X.\n\n1.1 Limits\n\n"
                           "## openfda\n\nbrand_name: Drug A\nroute: ORAL\n\n## status\n\nOngoing")
    field = out["segments"][1]
    assert md[field["source"]["start"]:field["source"]["end"]].startswith("**indications_and_usage**")
    # v14：字段里的 HTML 表格写成 Markdown 表格（表题在前）
    table = ('**adverse_reactions_table**: ["<table><caption>Table 1</caption><tr><th>Event</th><th>n</th></tr>'
             '<tr><td>Nausea</td><td>5</td></tr></table>"]')
    assert ct.clean_markdown(table, source_id="fda_api_drug_label")["text"] == (
        "## adverse_reactions_table\n\nTable 1\n\n| Event | n |\n| --- | --- |\n| Nausea | 5 |")


def test_chictr_contact_lines_are_left_out():
    md = "# 试验\n\n注册号：ChiCTR1\n申请注册联系人电话：+86 1\nApplicant：Zhan\nApplicant's institution：Hospital\n研究负责人：王"
    out = ct.clean_markdown(md, source_id="chictr")
    assert "+86" not in out["text"] and "Zhan" not in out["text"]
    assert "Applicant's institution：Hospital" in out["text"] and "研究负责人：王" in out["text"]
    assert out["warnings"] == ["excluded_by_rule:" + ct.CONTACT_RULE]
    # 不在联系方式名单里的来源不动（nmpa 自 T1-01 起也去邮箱、电话的值，见 CONTACT_VALUE_SOURCES）
    assert "+86" in ct.clean_markdown(md, source_id="pubmed")["text"]


# ---------------------------------------------------------------- literature

def lit(record):
    return json.dumps(record, ensure_ascii=False)


RECORD = {
    "source": "MED", "id": "123",
    "title": "Drug X in NSCLC: <i>no significant</i> benefit [Retracted]",
    "abstractText": ("<h4>BACKGROUND</h4>Patients received 10 mg/kg.<br/>ALT ≥3×ULN in 2.1%; "
                     "\"not\" inferior.\n\n<b>Corrected</b> 5 μg/mL, 约 30% 疑似无显著获益，未见死亡。"),
    "authorList": {"author": [{"title": "decoy"}]},
}


def test_literature_title_abstract_key_terms_and_tags():
    raw = lit(RECORD)
    out = ct.clean_literature(raw)
    assert_shape(out)
    title, abstract = out["segments"]
    assert title["kind"] == "title" and abstract["kind"] == "abstract"
    assert seg_text(out, title) == "Drug X in NSCLC: no significant benefit [Retracted]"
    assert seg_text(out, abstract) == ("BACKGROUND Patients received 10 mg/kg. ALT ≥3×ULN in 2.1%; "
                                       "\"not\" inferior.\nCorrected 5 μg/mL, "
                                       "约 30% 疑似无显著获益，未见死亡。")
    for term in ["no significant", "Retracted", "mg/kg", "≥3×ULN", "2.1%", "not", "Corrected", "μg/mL",
                 "约", "疑似", "无显著", "未见"]:
        assert term in out["text"], term
    assert out["text"] == seg_text(out, title) + "\n\n" + seg_text(out, abstract)
    assert title["source"]["json_pointer"] == "/title"
    assert abstract["source"]["json_pointer"] == "/abstractText"
    assert out["language"] == "en"
    assert out["warnings"] == []


@pytest.mark.parametrize("dump", [
    lambda r: json.dumps(r, ensure_ascii=False),
    lambda r: json.dumps(r, ensure_ascii=True, indent=2, sort_keys=True),
])
def test_literature_offsets_point_at_string_literal(dump):
    raw = dump(RECORD)
    out = ct.clean_literature(raw)
    for seg, key in zip(out["segments"], ["title", "abstractText"]):
        src = seg["source"]
        # source 是 JSON 字符串字面量去掉两侧引号后的内容：补回引号即可 json.loads 回原值
        assert raw[src["start"] - 1] == '"' and raw[src["end"]] == '"'
        assert json.loads(raw[src["start"] - 1:src["end"] + 1]) == RECORD[key]
        assert ct.normalize_whitespace(ct.strip_simple_html(RECORD[key])) == seg_text(out, seg)


def test_literature_sup_sub_keep_their_meaning():
    out = ct.clean_literature(lit({"title": "IC<sub>50</sub> of 10<sup>-3</sup> M", "abstractText": "x"}))
    assert out["text"].startswith("IC_(50) of 10^(-3) M")
    assert "html_sup_sub_unpaired" not in out["warnings"]


def test_sup_sub_variants():
    assert ct.strip_simple_html("CO<SUB>2</SUB>, Ca<sup>2+</sup>, x<inf>i</inf>") == "CO_(2), Ca^(2+), x_(i)"
    assert ct.strip_simple_html("10<sup class='a'><i>-3</i></sup>") == "10^(-3)"
    assert ct.strip_simple_html("p<sup></sup>") == "p"  # 空上标不留空括号
    assert ct.strip_simple_html("p < 0.05 and ALT>3") == "p < 0.05 and ALT>3"  # 比较符不是标签


def test_unpaired_sup_sub_is_flagged():
    out = ct.clean_literature(lit({"title": "dose 10<sup>-3 M", "abstractText": "x"}))
    assert "html_sup_sub_unpaired" in out["warnings"]
    assert "<sup>" not in out["text"]


def test_literature_no_abstract():
    out = ct.clean_literature(lit({"title": "【更正】 某药 不良反应", "abstractText": ""}))
    assert out["text"] == "【更正】 某药 不良反应"
    assert [s["kind"] for s in out["segments"]] == ["title"]
    assert out["warnings"] == ["no_abstract"]
    assert out["language"] == "zh"
    assert ct.clean_literature(lit({"title": "T"}))["warnings"] == ["no_abstract"]


def test_literature_no_body_and_bad_json():
    out = ct.clean_literature(lit({"id": "1"}))
    assert out["text"] == "" and out["warnings"] == ["no_abstract", "no_title", "no_body"]
    bad = ct.clean_literature("{not json")
    assert bad["text"] == "" and bad["segments"] == [] and bad["warnings"] == ["invalid_json", "no_body"]
    arr = ct.clean_literature("[1, 2]")
    assert arr["warnings"] == ["not_a_record", "no_body"]


def test_rewritten_registry_pages_keep_only_the_original_part():
    md = "# 某试验\n\n本研究是一项随机对照研究，采用平行设计。\n\n## 纳入标准\n\n改写过的标准\n\n---\n\n## 原始注册信息\n\n注册号：ChiCTR2400000001\n\n纳入标准：原文"
    out = ct.clean_markdown(md, source_id="chictr")
    assert out["text"].startswith("注册号：ChiCTR2400000001") and "改写过的标准" not in out["text"]
    for seg in out["segments"]:  # 删的是整块，偏移仍逐字回指
        assert ct.normalize_whitespace(md[seg["source"]["start"]:seg["source"]["end"]]) == seg_text(out, seg)


def test_fiercepharma_template_drops_navigation_and_footer_only_for_that_site():
    body = "Pfizer said on Tuesday that its phase 3 trial met the primary endpoint in adults."
    md = "\n\n".join(["# Pfizer trial", "Fierce Pharma", "Subscribe", "Oncology", body, body, body,
                       "© 2026 Questex LLC. All rights reserved."])
    out = ct.clean_markdown(md, source_id="fiercepharma")
    assert out["text"] == "\n\n".join(["# Pfizer trial", body, body, body])
    other = ct.clean_markdown(md, source_id="nmpa")
    assert "Subscribe" in other["text"] and "©" in other["text"]


def test_nmpa_attachment_text_starts_with_its_notice_and_long_tables_repeat_the_header():
    from clean.clean_stage import attachment_with_parent

    facts = {"parent_title": "国家药监局关于注销药品注册证书的公告（2026年第106号）", "parent_doc_number": "2026年第106号",
             "parent_publish_date": "2026-11-11"}
    table = "| 序号 | 药品名称 |\n| --- | --- |\n" + "\n".join("| %d | %s |" % (i, "片" * 500) for i in range(8))
    text = attachment_with_parent("附件.docx", facts, "注销目录\n\n" + table)
    head, lead, *groups = text.split("\n\n")
    # 唯一的 # 标题：附件的真实名字（文件名只是“附件”，用正文开头的题名）加所属公告、文号、日期——知识库每块的
    # 标题路径都以它开头（第二轮审计 B-D3、C-K1）
    assert head == ("# 注销目录（所属公告：国家药监局关于注销药品注册证书的公告（2026年第106号），"
                    "发布日期：2026-11-11）")
    assert lead == "注销目录" and len(groups) > 1
    tables = [g for g in groups if not g.startswith("# ")]
    assert all(g.startswith("| 序号 | 药品名称 |\n| --- | --- |\n") for g in tables)
    # 没有小标题的长附件：表格组之间重复第 1 级标题（续），知识库每一块开头都是附件名和所属公告
    assert [g for g in groups if g.startswith("# ")] == [head + "（续）"] * (len(tables) - 1)
    cleaned = ct.clean_markdown(text)
    assert cleaned["text"] == text and [s["kind"] for s in cleaned["segments"]][:2] == ["heading", "paragraph"]


def test_nmpa_attachment_headings_follow_the_numbering_rule_and_every_chunk_gets_the_parent():
    from clean.clean_stage import attachment_name, attachment_with_parent

    facts = {"parent_title": "某公告", "parent_publish_date": "2026-11-11"}
    body = ("附件1\n\n某办法\n\n第一章 总 则\n\n第一条（目的） 为了规范。\n\n一、警示语应包含：\n\n"
            "1.有证据表明，发病率较低；\n\n第二章 附则\n\n第九条 本办法自发布之日起施行。\n\n二、其他")
    lines = attachment_with_parent("附件1.docx", facts, body, promote=True).split("\n\n")
    assert lines[0] == "# 附件1 某办法（所属公告：某公告，发布日期：2026-11-11）"
    assert lines[1:] == ["附件1", "某办法", "## 第一章 总 则", "### 第一条（目的）", "为了规范。", "#### 一、警示语应包含：",
                         "1.有证据表明，发病率较低；", "## 第二章 附则", "第九条 本办法自发布之日起施行。",
                         "二、其他"]  # 文末的标题后面没有内容：不当标题
    assert attachment_name("食药监药化监便函 [2014]102号附件1.doc", "## 附件1\n\n药品GMP附录") == "附件1 药品GMP附录"
    assert attachment_name("处方药网络零售合规指南.doc", "") == "处方药网络零售合规指南"


# ---- 联系人：公司公告、新闻稿、监管信件里的邮箱和电话只去值（T1-01） ---------------------------------------------

CONTACT_PAGE = (
    "# Acme reports results\n\n"
    "Acme (NASDAQ: ACME) reported revenue of $1,234.5 million for 2024-05-01; trial NCT04961996 enrolled 300.\n\n"
    "Media contact: Jane Doe, jane.doe@example.com, +41 61 688 11 11\n\n"
    "Investors: (650) 225-1000 or 650-225-1000 or 1-800-438-1985; fax 650.225.1001\n\n"
    "HK office Tel: (852) 2522 1234; US Phone: (650 ) 225-1002, ( 650 ) 225-1003\n\n"
    "| Name | Phone |\n| --- | --- |\n| IR | +1 212-733-2323 |\n"
)


@pytest.mark.parametrize("source", ["sec_8k", "sec_filings", "roche", "nmpa", "cde", "fda_crl", "hkex_reports"])
def test_contact_values_removed_for_listed_sources(source):
    out = ct.clean_markdown(CONTACT_PAGE, source_id=source)
    for value in ("jane.doe@example.com", "+41 61 688 11 11", "(650) 225-1000", "650-225-1000",
                  "1-800-438-1985", "650.225.1001", "+1 212-733-2323", "(852) 2522 1234", "(650 ) 225-1002", "( 650 ) 225-1003"):
        assert value not in out["text"], value
    # 数字类的正文不受影响：金额、日期、登记号、股票代码；人名和单位名照留
    for kept in ("$1,234.5 million", "2024-05-01", "NCT04961996", "NASDAQ: ACME", "| IR |"):
        assert kept in out["text"], kept
    # 只去值的来源人名照留；新闻稿类来源“Media contact: …”这一行整行去（稿末联系人块）
    assert ("Jane Doe" in out["text"]) == (source not in ct.PRESS_CONTACT_SOURCES)
    assert "excluded_by_rule:" + ct.CONTACT_RULE in out["warnings"]
    for seg in out["segments"]:  # 每一段仍是原文里的连续区间（表格行和登记平台一样整行保留、只去值，不比）
        if seg_text(out, seg).startswith("|"):
            continue
        src = seg["source"]
        assert ct.normalize_whitespace(CONTACT_PAGE[src["start"]:src["end"]]) == seg_text(out, seg)


def test_contact_values_kept_for_unlisted_sources():
    out = ct.clean_markdown(CONTACT_PAGE, source_id="pubmed")
    assert "jane.doe@example.com" in out["text"] and "+41 61 688 11 11" in out["text"]


@pytest.mark.parametrize("line", [
    "Dose 10-20 mg on days 1-14, cycle 2024-01-15.",
    "Protocol 2019-003-1234 and EudraCT 2020-001234-56.",
    "Shares rose 3.5% to 123.456 on volume 1,234,567.",
    "CAS 1234-56-7, ISBN 978-3-16-148410-0.",
])
def test_contact_value_pattern_leaves_ordinary_numbers(line):
    assert ct._CONTACT_VALUE.search(line) is None, line


# ---- 新闻稿稿末联系人块整块去掉（T1-01，M64 试读发现） -----------------------------------------------------------

PRESS = (
    "# Zai Lab Announces Results\n\n"
    "SHANGHAI and CAMBRIDGE, Mass. -- Zai Lab Limited (NASDAQ: ZLAB) today announced topline results for ZL-2306 "
    "in NCT05535933, with revenue of $100.2 million.\n\n"
    "## About Zai Lab\n\nZai Lab is a patient-focused biopharmaceutical company.\n\n"
    "Investor Relations:\nChristine Chiou / Lina Zhang\n+1 (917) 226-6235 / +86 136 8257 6943\n"
    "christine.chiou1@zailaboratory.com / lina.zhang@zailaboratory.com\n\n"
    "**Media:**\nShaun Maccoun / Xiaoyu Chen\n+1 (857) 270-8854 / +86 185 0015 5011\n"
    "media@zailaboratory.com\n\n"
    "### Forward-Looking Statements\n\nThis press release contains forward-looking statements.\n"
)


@pytest.mark.parametrize("source", sorted(ct.PRESS_CONTACT_SOURCES))
def test_press_release_contact_block_removed(source):
    out = ct.clean_markdown(PRESS, source_id=source)
    for gone in ("Christine Chiou", "Lina Zhang", "Shaun Maccoun", "Xiaoyu Chen", "zailaboratory.com",
                 "Investor Relations", "**Media:**", "226-6235"):
        assert gone not in out["text"], gone
    for kept in ("Zai Lab Limited (NASDAQ: ZLAB)", "NCT05535933", "$100.2 million", "## About Zai Lab",
                 "patient-focused", "### Forward-Looking Statements", "forward-looking statements."):
        assert kept in out["text"], kept
    assert "excluded_by_rule:" + ct.CONTACT_RULE in out["warnings"]
    for seg in out["segments"]:
        src = seg["source"]
        assert ct.normalize_whitespace(PRESS[src["start"]:src["end"]]) == seg_text(out, seg)


def test_press_contact_block_chinese_and_inline():
    page = ("# 公司公告\n\n公司今日宣布 ZL-2306 获批。\n\n投资者关系：\n张三，投资者关系总监\n电话：021-61632588\n\n"
            "Media Contact: Jane Doe, Head of Communications\n\n关于公司\n\n公司简介正文。\n")
    out = ct.clean_markdown(page, source_id="rss_press")
    assert "张三" not in out["text"] and "61632588" not in out["text"] and "Jane Doe" not in out["text"]
    assert "ZL-2306 获批" in out["text"] and "关于公司" in out["text"] and "公司简介正文" in out["text"]


def test_press_contact_block_only_for_press_sources():
    assert "Christine Chiou" in ct.clean_markdown(PRESS, source_id="pubmed")["text"]


def test_a_long_paragraph_after_the_heading_ends_the_block():
    page = ("# Note\n\nContacts\n\n" + "Contacts with regulators continued throughout the year and the company "
            "expects further discussions on the design of the confirmatory study, which remains on track for 2026 start.\n")
    out = ct.clean_markdown(page, source_id="sec_8k")
    assert "confirmatory study" in out["text"]
