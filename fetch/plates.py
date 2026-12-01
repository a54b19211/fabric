"""盘子清单（fetch/plates.json，M35-R1）：每个定时计划该采什么、采多少、允许差多少。人写，改档位只改那个文件并升版本号。

这个模块只读清单，不连库、不出网：
  - load()：整份清单 {"version", "plates": [{watch_id, tier, plate, since, total_from, tolerance}]}
  - by_watch()：{watch_id: 一项}
  - tier_of(watch_id)：某个计划的档位（清单里没有它是 None）
  - enabled_tiers()：调度要读的档位，环境变量 DATAFABRIC_TIERS（逗号分隔，默认 must）
  - is_scheduled(item, tiers)：这一项会不会被调度：档位在 tiers 里，或清单里单独写了 "open": true；off 档任何时候都不读
  - open_watches()：清单里单独打开（"open": true）的入口名单（off 档的不算）
  - lint()：清单和 fetch/catalog.py · WATCHES 一一对应吗，受理往年的入口连不连得上去年（missing_years）（ops/coverage.py --lint）
  - since_of(item)：起点日期，"current_year" 现算成当年 1 月 1 日
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PATH = Path(__file__).with_name("plates.json")
TIERS = ("must", "should", "may", "off")  # 必采、公告档、可采、不采
TOTAL_FROM = ("site", "api", "pages", "none")  # 页面自己报总数、官方接口能数、只能翻到底数行数、没有总数
DEFAULT_TIERS = "must"
YEAR_ENTRY = re.compile(r"^cde-xxgk-1-(\d{4})$")  # 受理往年的入口
FIRST_YEAR = 2016


def today() -> date:
    """北京时间的今天；测试把它换成固定日期。"""
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def since_of(item: dict, on: date | None = None) -> str | None:
    """清单一项的起点日期。"current_year" 的意思是当年 1 月 1 日，用的时候现算（M44-R6）。"""
    value = item.get("since")
    return f"{(on or today()).year}-01-01" if value == "current_year" else value


def missing_years(on: date | None = None) -> list[int]:
    """受理往年的入口要从 2016 连到去年：计划（fetch/catalog.py · WATCHES）和清单里任一边缺哪一年，就列哪一年。"""
    from fetch.catalog import WATCHES

    last = (on or today()).year - 1
    wanted = set(range(FIRST_YEAR, last + 1))
    in_watches = {int(m.group(1)) for w in WATCHES if (m := YEAR_ENTRY.match(w["id"]))}
    in_plates = {int(m.group(1)) for item in load()["plates"] if (m := YEAR_ENTRY.match(item["watch_id"]))}
    return sorted((wanted - in_watches) | (wanted - in_plates))


def load() -> dict:
    return json.loads(PATH.read_text(encoding="utf-8"))


def by_watch() -> dict[str, dict]:
    return {item["watch_id"]: item for item in load()["plates"]}


def tier_of(watch_id: str) -> str | None:
    item = by_watch().get(watch_id)
    return item["tier"] if item else None


def enabled_tiers() -> set[str]:
    """调度读哪些档：DATAFABRIC_TIERS，逗号分隔，没给就是 must。写了不认识的档名报 ValueError。"""
    given = os.environ.get("DATAFABRIC_TIERS", DEFAULT_TIERS)
    names = {name.strip() for name in given.split(",") if name.strip()}
    unknown = sorted(names - set(TIERS))
    if unknown or not names:
        raise ValueError("DATAFABRIC_TIERS 里有不认识的档：" + ",".join(unknown or [given]))
    return names


def is_scheduled(item: dict, tiers: set[str]) -> bool:
    """调度读不读这一项（M35-R8）：off 档任何时候都不读，写了 open 也不读；其余档在 tiers 里，或清单里单独写了 "open": true。"""
    if item["tier"] == "off":
        return False
    return item["tier"] in tiers or item.get("open") is True


def open_watches() -> list[str]:
    """清单里单独打开的入口（"open": true，off 档的不算），按名字排。初始清单里一个都没有。"""
    return sorted(item["watch_id"] for item in load()["plates"] if item.get("open") is True and item["tier"] != "off")


def lint() -> dict:
    """清单和计划对不对得上：{"watches", "in_plates", "missing", "extra", "tiers", "open", "scheduled"}。
    open 是清单里单独打开的入口名单；scheduled 是按当前环境（DATAFABRIC_TIERS 加 open）会被调度的计划数。
    missing 是计划里有、清单里没有的；extra 是清单里有、计划里没有的；条数对不上（如清单里重复写了一项）也算对不上。"""
    from fetch.catalog import WATCHES

    watch_ids = [watch["id"] for watch in WATCHES]
    listed = [item["watch_id"] for item in load()["plates"]]
    return {
        "watches": len(watch_ids),
        "in_plates": len(listed),
        "missing": sorted(set(watch_ids) - set(listed)),
        "extra": sorted(set(listed) - set(watch_ids)),
        "tiers": dict(Counter(item["tier"] for item in load()["plates"])),
        "open": open_watches(),
        "missing_years": missing_years(),
        "scheduled": sum(is_scheduled(by_watch()[watch_id], enabled_tiers()) for watch_id in watch_ids if watch_id in by_watch()),
    }
