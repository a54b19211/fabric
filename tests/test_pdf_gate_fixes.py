"""PDF 门修复：局部乱码拒收、宽表和无框数字表不用文字层、跨页表续页不算缺页（clean/garble.py、clean/attachment_parse.py）。"""
from clean import attachment_parse, garble


def test_garbled_lines():
    assert garble.garbled_lines("正常的一行。\nϗɝ 5 380,706\n收入") == ["ϗɝ 5 380,706"]
    assert garble.garbled_lines("ٰ΅˾໮j 2373")  # 港股"股份代號"那行的乱码
    assert garble.garbled_lines("江江苏苏恒恒瑞瑞医药")  # 加粗画两遍读成的叠字
    assert garble.garbled_lines(" 私用区")
    assert garble.garbled_lines("⼈⽣")  # 康熙部首
    assert not garble.garbled_lines("α-淀粉酶 β 受体 μg/mL Cmax 研究研究")  # 希腊字母、单个叠字不算


def test_complex_table_page():
    assert garble.complex_table_page([10], []) == "wide_table"
    assert garble.complex_table_page([3], []) is None
    rows = ["收入 5 380,706 320,111", "銷售成本 (120,345) (98,765)", "毛利 260,361 221,346", "其他收入 1,234 2,345"]
    assert garble.complex_table_page([], rows) == "numeric_table"
    prose = ["公司于2024年1月召开董事会。", "本次会议应到董事9名。", "截至2025年6月，累计入组123例。"]
    assert garble.complex_table_page([], prose * 3) is None


def test_continued_table_pages():
    blocks = [{"type": "table", "page_idx": 1, "table_body": "<table><tr><td>a</td></tr></table>"},
              {"type": "table", "page_idx": 2, "table_body": ""},
              {"type": "table", "page_idx": 3, "table_body": ""},
              {"type": "table", "page_idx": 0, "table_body": ""}]
    assert attachment_parse.continued_table_pages(blocks) == {2, 3}
    assert attachment_parse.continued_table_pages([{"type": "table", "page_idx": 2, "table_body": ""}]) == set()


def test_parser_result_with_garble_is_not_parsed(monkeypatch, tmp_path):
    copy = tmp_path / "original.pdf"
    copy.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(attachment_parse, "_plan", lambda ext: [
        ("mineru", lambda p: {"success": True, "markdown": "標題\n\nϗɝ 5 380,706"}, None)])
    result = attachment_parse._parse_copy(copy, ".pdf")
    assert result["status"] == "incomplete" and result["error"].startswith("incomplete:garbled")


def test_cell_overflow_rejects_glued_header():
    class Reader:
        frags = [{"x": 101.0, "y": 500.0, "size": 10.0, "text": "解锁期公司业绩考核目标"},
                 {"x": 101.0, "y": 480.0, "size": 10.0, "text": "第一期"}]

    table = ([100.0, 140.0, 400.0], [510.0, 490.0, 470.0], [], [(100.0, 470.0, 510.0), (140.0, 470.0, 510.0),
                                                                (400.0, 470.0, 510.0)])
    assert attachment_parse._cell_overflow({"reader": Reader(), "tables": [table]}) == "cell_overflow"
    Reader.frags = Reader.frags[1:]
    assert attachment_parse._cell_overflow({"reader": Reader(), "tables": [table]}) is None
