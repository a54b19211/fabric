"""已核实的死链清单（fetch/deadlinks.json）：站上列了、点进去却是站点自己的错误页（核过两天）。只管对账记账：
对账时清单里的网址若还在本周期的没读到里，就从没读到挪到跳过（fetch/coverage.py）；不拦读，以后读到了照常存，那一条应从清单拿掉。
所有入口共用一份，用 watch_id 区分。字段：watch_id、url、title、listed_date（列表上的标题和日期，没有记下的是空字符串）、checked、site_said。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

FILE = Path(__file__).with_name("deadlinks.json")
FIELDS = ("watch_id", "url", "title", "listed_date", "checked", "site_said")


@lru_cache(maxsize=1)
def load() -> dict:
    data = json.loads(FILE.read_text(encoding="utf-8"))
    for item in data["items"]:
        missing = [name for name in FIELDS if name not in item]
        if missing:
            raise ValueError(f"deadlinks.json 缺字段 {missing}: {item.get('url')}")
    return data


def urls(watch_id: str) -> set[str]:
    return {item["url"] for item in load()["items"] if item["watch_id"] == watch_id}


def count(watch_id: str) -> int:
    return len(urls(watch_id))
