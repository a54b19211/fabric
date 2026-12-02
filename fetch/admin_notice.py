"""行政杂项打标（12-02）：药审中心栏目里的招聘、党建、预算决算、采购这类机构内部事务，和药无关。只按标题里的词认（词表在
fetch/admin_notice.json），只打标不删、不写库：家底页的样例带 admin_notice，雷达首页"刚刚入库"滚动条跳过打了标的；栏目条数、
小窗、对账都照旧。采集资产总账（ops/ledger.py）按同一张词表数各来源打了标的有几篇（regex_sql 给库里数用）。"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

RULES = Path(__file__).with_name("admin_notice.json")


@lru_cache(maxsize=1)
def rules() -> dict:
    return json.loads(RULES.read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def _pattern(source_id: str):
    words = rules()["sources"].get(source_id) or []
    return re.compile("|".join(re.escape(w) for w in words)) if words else None


def is_admin_notice(source_id: str | None, title: str | None) -> bool:
    """这个来源的这条标题是不是行政杂项。没有词表的来源一律不是。"""
    pattern = _pattern(source_id or "")
    return bool(pattern and title and pattern.search(title))


def sources() -> list[str]:
    return sorted(rules()["sources"])


def regex_sql(source_id: str) -> str | None:
    """同一张词表给 PostgreSQL 的 ~ 用（词里没有正则元字符；有的话转义）。没有词表是 None。"""
    words = rules()["sources"].get(source_id) or []
    return "|".join(re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", w) for w in words) or None
