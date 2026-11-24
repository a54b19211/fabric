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
