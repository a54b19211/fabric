"""解析结果里的局部乱码和"表格不能靠文字层读"的判定（PDF 解析质量门，主人 12-03 修复要求 (a)(b)）。

乱码按行查（单独一行、加粗标题、表头里的也算），一行里出现下面任何一种就算这一行乱码：
- 私用区字符、U+FFFD 替换字符、控制字符；
- 康熙部首、部首补充（"⼈⽣"这类本该是普通汉字的部首字符）；
- 本库正文不该出现的文字：希伯来、阿拉伯、叙利亚、它拿、南亚各文字、泰文、格鲁吉亚、亚美尼亚；
- 伪拉丁：拉丁扩展 B、IPA、希腊科普特扩展（"ϗɝ"这类）；连着 3 个以上的西里尔字母；补充私用区；
- 加粗画两遍读成的叠字：连着 3 组以上"两个相同汉字"（"江江苏苏恒恒瑞瑞"）。
宽表、无框数字表（pypdf_text 读不好，禁止用文字层，交 MinerU）：
- 画线表格 5 列以上；
- 一页上（画线表格以外）有 4 行以上，每行有 3 个以上用空隙隔开的数字（财务报表、无竖线的多列数字表）。
"""
from __future__ import annotations

import re

ODD = re.compile(
    "[\ue000-\uf8ff\ufffd\u0000-\u0008\u000b\u000c\u000e-\u001f"
    "\u2e80-\u2fdf"                       # 部首补充、康熙部首
    "\u0590-\u08ff"                       # 希伯来、阿拉伯、叙利亚、它拿、NKo 等
    "\u0900-\u0dff\u0e00-\u0e7f"          # 南亚各文字、泰文
    "\u10a0-\u10ff\u0530-\u058f"          # 格鲁吉亚、亚美尼亚
    "\u0180-\u024f\u0250-\u02af"          # 拉丁扩展 B、IPA（伪拉丁）
    "\u03e2-\u03ff"                       # 希腊科普特扩展（ϗ 等）
    "]|[\u0400-\u04ff]{3,}|[\U000f0000-\U0010ffff]")
DOUBLED = re.compile(r"(?:([\u4e00-\u9fff])\1){3,}")
NUMBER = re.compile(r"(?<![\w.])\(?-?\d{1,3}(?:,\d{3})+(?:\.\d+)?\)?%?|(?<![\w.])\(?-?\d+\.\d+\)?%?|(?<![\w.,])\d{3,}(?![\w.,])")
YEARISH = re.compile(r"^\(?(?:19|20)\d{2}(?:\.\d{1,2})?\)?$")  # 年份、"1978.07"这类年月：不算表格数字（简历、日期行）
WIDE_TABLE_COLUMNS = 5
NUMERIC_LINES_PER_PAGE = 4
NUMBERS_PER_LINE = 3


def garbled_lines(text: str) -> list[str]:
    """解析结果里有乱码的行（去掉首尾空白，最多取 120 字）。"""
    return [line.strip()[:120] for line in (text or "").split("\n") if ODD.search(line) or DOUBLED.search(line)]


FORMATTED = re.compile(r"\d,\d{3}|\d\.\d|^\(|\)$")


def numeric_line(text: str) -> bool:
    """这一行像财务表的一行：单独成段的（3 位以上）数字 3 个以上，或带千分位、小数、括号负数的 2 个以上
    （"收入 5 380,706 320,111"）。紧挨汉字的数字（"2024年"）、年份和年月（"1978.07"）、一两位数（日期里的月日）不算。"""
    nums = [n for n in NUMBER.findall(text or "") if not YEARISH.match(n)]
    return len(nums) >= NUMBERS_PER_LINE or sum(1 for n in nums if FORMATTED.search(n)) >= 2


def complex_table_page(columns: list[int], flow_lines: list[str]) -> str | None:
    """一页的画线表格列数和表格以外的各行文字 → 不能用文字层读的原因（wide_table / numeric_table），没有就 None。"""
    if any(c >= WIDE_TABLE_COLUMNS for c in columns):
        return "wide_table"
    if sum(1 for line in flow_lines if numeric_line(line)) >= NUMERIC_LINES_PER_PAGE:
        return "numeric_table"
    return None
