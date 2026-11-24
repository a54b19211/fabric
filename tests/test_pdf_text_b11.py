"""CDE 审计 B11：PDF 文字层读法的几处修正（片段取自 CDE 指导原则附件，不放整份文件）。"""

from clean import pdf_text


def _frag(x, y, text, size=10.0, mcid=None):
    return {"x": x, "y": y, "size": size, "text": text, "mcid": mcid}


def test_toc_leaders_become_one_space():
    """#18：e3ed58dd 目录行“一、概述........ ........ 1”，点线占字数、进切块。"""
    assert pdf_text.without_leaders("一、概述........ ........ 1") == "一、概述 1"
    assert pdf_text.without_leaders("（二）适用范围 .. …. 3") == "（二）适用范围 3"
    assert pdf_text.without_leaders("第 2（3…）轮正式测试……") == "第 2（3…）轮正式测试……"  # 省略号照旧
    lines = pdf_text._lines([_frag(90, 700, "1.1 背景..............................2")])
    assert lines[0][3] == "1.1 背景 2"


def test_pharmacokinetic_subscripts_join_formula_letters_keep_marks():
    """#15：d49c5247 的“峰浓度（C_(max)）”检索不到 Cmax；9cc8b182 的化学式 C_(a)H_(b) 不能拼成“CaHb”（Ca 是钙）。"""
    from clean.headings import scripted

    assert scripted("max", "sub") == "max" and scripted("lag", "sub") == "lag" and scripted("ss", "sub") == "ss"
    assert scripted("a", "sub") == "_(a)" and scripted("2", "sub") == "₂" and scripted("max", "sup") == "^(max)"
    main = _frag(90, 700, "峰浓度（C", size=10.0)
    sub = _frag(90 + pdf_text._width("峰浓度（C", 10.0), 698.5, "max", size=6.5)
    tail = _frag(sub["x"] + pdf_text._width("max", 6.5), 700, "）附近", size=10.0)
    assert pdf_text._lines([main, sub, tail])[0][3] == "峰浓度（Cmax）附近"


def test_text_continuing_into_another_marked_content_survives_actual_text():
    """#14：2a6ac88b 第 4 页“1 个月以上，符合带状疱疹后神经痛疼痛的持续时间”整行丢了：“1”用没有字码映射的等线画、
    标记内容（MCID 11）有 ActualText“1”；pypdf 把下一个标记内容的字以 (0,0) 接在后面，补 ActualText 时一起换掉了。"""
    page = object.__new__(pdf_text._Page)
    page.frags, page._lost, page._actual = [], {}, {11: "1", 12: "个月以上，符合带状疱疹后神经痛疼痛的持续时间"}
    one, dengxian = [1, 0, 0, 1, 0, 0], {"/BaseFont": "/ABCDEE+等线", "/Subtype": "/TrueType"}
    page._marks = [11]
    page._text("1", one, [1, 0, 0, 1, 90, 629], dengxian, 16)
    page._marks = [12]
    page._text(" 个月以上，符合带状疱疹后神经痛疼痛的持续时间", one, [1, 0, 0, 1, 0, 0], None, 16)
    page._recover()
    assert pdf_text._lines(page.frags)[0][3] == "1 个月以上，符合带状疱疹后神经痛疼痛的持续时间"


def test_misrecorded_brackets_in_tounicode_are_corrected():
    """#14：Word 导出的仿宋_GB2312 子集 ToUnicode 表（c9058462 第 8 页 F8 原样截取）把空格字形 CID 3 记成“（”、
    “（”的字形 010F 记成空格（“封端 如适用）”）；“《”的字形 0077 也记成空格（9a11c089：“按照  药品上市后……》”）。"""
    cmap = ("1 beginbfchar\n<0003> <FF08>\nendbfchar\n1 beginbfrange\n<0063> <0064> <3001>\nendbfrange\n"
            "2 beginbfrange\n<0077> <0078> [<0020> <300B>]\n<010F> <0110> [<0020> <FF09>]\nendbfrange\n")
    entries = pdf_text.cmap_entries(cmap)
    assert entries[0x63] == "、" and entries[0x64] == "。" and entries[0x110] == "）"
    assert pdf_text.bracket_fixes(entries) == {3: " ", 0x77: "《", 0x10F: "（"}
    # 正常的表不动：空格就是 CID 3，括号各有自己的字形
    fine = "2 beginbfchar\n<0003> <0020>\n<010F> <FF08>\nendbfchar\n1 beginbfrange\n<0110> <0110> <FF09>\nendbfrange\n"
    assert pdf_text.bracket_fixes(pdf_text.cmap_entries(fine)) == {}


def _read(lines):
    return {"plain": "", "reader": object(), "tables": [], "lines": lines}


def test_running_heads_repeated_on_every_page_are_dropped():
    """#13：a434e6e1（12 页）每页顶上“eCTD验证标准V1.1”、底下“第 2 页，共 12 页”留在正文里。"""
    assert pdf_text._is_page_number("第 2 页，共 12 页") and pdf_text._is_page_number("第3页 共12页")
    reads = [_read([(560, 700, 790, "eCTD验证标准V1.1", 9), (500, 50, 790, f"第 {n} 部分正文", 10),
                    (60, 50, 790, tail, 10)]) for n, tail in enumerate("甲乙丙丁戊", 1)]
    heads = pdf_text.running_heads(reads)
    assert heads == {("top", "eCTD验证标准V#.#")}  # 底下一行每页不同，不算
    kept = [line for i, line in enumerate(reads[0]["lines"])
            if pdf_text._edge_key(reads[0]["lines"], [], i) not in heads]
    assert [line[3] for line in kept] == ["第 1 部分正文", "甲"]
    # 只在两页上出现的不算
    assert pdf_text.running_heads(reads[:2]) == frozenset()


def test_symbol_font_arrows_are_kept():
    """#16：80b7b9c3 第 10 页流程的 11 个箭头是 Symbol 字体 U+F0AE，以前当私用区字符删掉，读成“定义目标人群查阅文献”。"""
    line = pdf_text._lines([_frag(90, 700, "定义目标人群 查阅文献构建概念性框架")])[0][3]
    assert line == "定义目标人群→查阅文献→构建概念性框架"


def test_blank_page_does_not_send_a_text_pdf_to_mineru(tmp_path, monkeypatch):
    """F5：7fd0bc7b 两页、第 2 页空白：“读不出字的页不超过两成”不满足，整份交了 MinerU，MinerU 读不出贴图标题、
    又按 1/2 页记 incomplete。空白页（没有字也没有图）不计。"""
    import io

    from pypdf import PdfReader, PdfWriter

    from clean import attachment_parse as ap
    from tests.pdf_fixture import make_pdf

    writer = PdfWriter()
    writer.add_page(PdfReader(io.BytesIO(make_pdf("Training schedule of the first CDE cloud class 2026"))).pages[0])
    writer.add_blank_page(300, 144)
    path = tmp_path / "two.pdf"
    with path.open("wb") as stream:
        writer.write(stream)
    monkeypatch.setenv("DATAFABRIC_MINERU_MODE", "off")
    out = ap._pdf_text_layer(str(path))
    assert out["success"] and "Training schedule" in out["markdown"]
    assert ap._pdf_pages(path) == 1  # MinerU 页数对照也不算空白页


def _grid(xs, ys):
    hs = [(y, xs[0], xs[-1]) for y in ys]
    vs = [(x, ys[-1], ys[0]) for x in xs]
    return (xs, ys, hs, vs)


def test_collapsed_table_rows_are_split_into_their_cells():
    """#17：a434e6e1（eCTD验证标准）每一行是一次画出的，pypdf 只给整段起点，表头读成一格“序号描述说明严重程度”。"""
    table = _grid([52, 94, 329, 730, 783], [541, 520, 498, 481])
    frags = [_frag(53.8, 526, "序号 描述 说明 严重程度", 11.4),
             _frag(53.3, 486.6, "1.1 文件数量统计 显示当前序列中包含的所有文件的数量。 提示信息", 8.9),
             _frag(53.3, 503, "1.2 文件大小统计 显示当前序列所有文件的总容量大小。 提示信息", 8.9)]
    rows = pdf_text._table_markdown(table, frags).splitlines()
    assert rows[0] == "| 序号 | 描述 | 说明 | 严重程度 |"
    assert "| 1.1 | 文件数量统计 | 显示当前序列中包含的所有文件的数量。 | 提示信息 |" in rows
    # 只有一格画出了格子（不是整张表塌缩）、英文词之间的空格：不拆
    one = [_frag(53.8, 526, "序号", 11.4), _frag(96, 526, "Population pharmacokinetic(s) 群体药代动力学", 8.9)]
    assert pdf_text._table_markdown(table, one).splitlines()[0].startswith("| 序号 | Population pharmacokinetic(s)")


def _rar4(entries):
    """手写的 RAR 4.x：主文件头 + 每个文件一个文件头（名字 GBK、内容不压缩）+ 结束块。"""
    import struct

    out = b"Rar!\x1a\x07\x00" + struct.pack("<HBHH", 0, 0x73, 0, 13) + b"\x00" * 6
    for name, data, flags in entries:
        raw = name.encode("gbk")
        body = struct.pack("<IIBIIBBHI", len(data), len(data), 2, 0, 0, 29, 0x30, len(raw), 0x20) + raw
        out += struct.pack("<HBHH", 0, 0x74, 0x8000 | flags, 7 + len(body)) + body + data
    return out + struct.pack("<HBHH", 0, 0x7B, 0x4000, 7)


def test_rar_attachment_text_is_its_file_listing(tmp_path):
    """#10 / F6：64edaca1 的“eCTD技术规范V1.1及附件包.rar”记 unsupported，库里不知道包里有什么。"""
    import hashlib

    from clean import attachment_parse as ap

    path = tmp_path / "x.bin"
    path.write_bytes(_rar4([("附件2\\eCTD技术规范V1.1.pdf", b"%PDF-1.4 x", 0), ("附件2\\附件包", b"", 0x00E0),
                            ("附件2\\附件包\\cn-cv.xsd", b"<xsd/>", 0)]))
    out = ap.parse_file(store_path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(), file_ext=".bin")
    assert (out["status"], out["parse_method"], out["file_ext"]) == ("parsed", "archive_listing", ".rar")
    assert out["text"] == "压缩包内文件（2 个）：\n\n- 附件2/eCTD技术规范V1.1.pdf\n- 附件2/附件包/cn-cv.xsd"
    path.write_bytes(b"Rar!\x1a\x07\x01\x00 rar5")  # RAR 5：读不出，照旧 unsupported
    out = ap.parse_file(store_path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(), file_ext=".bin")
    assert out["status"] == "unsupported"
