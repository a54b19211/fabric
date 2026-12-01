"""港交所公告 PDF 按类别领（M65）：类别匹配、领取顺序。替身，不连库、不出网。"""

import re

from clean import derived_text as dt

CATS = {
    "財務報表/環境、社會及管治資料 - [年報]": 0,
    "財務報表/環境、社會及管治資料 - [年報 / 環境、社會及管治資料/報告]": 0,
    "財務報表/環境、社會及管治資料 - [中期/半年度報告]": 0,
    "財務報表/環境、社會及管治資料 - [環境、社會及管治資料/報告]": None,  # ESG 单独报告不在清单
    "公告及通告 - [內幕消息]": 1,
    "公告及通告 - [須予披露的交易]": 1,
    "公告及通告 - [股息或分派 / 內幕消息]": 1,  # 联名标签
    "公告及通告 - [其他-業務發展最新情況]": 1,
    "公告及通告 - [海外監管公告-其他]": 2,
    "公告及通告 - [末期業績]": 2,
    "公告及通告 - [中期業績]": 2,
    "公告及通告 - [主要交易]": 2,
    "公告及通告 - [關連交易]": 2,
    "公告及通告 - [持續關連交易]": 2,
    "公告及通告 - [季度業績]": None,
    "公告及通告 - [非常重大的收購事項]": None,
    "公告及通告 - [內幕消息 / 末期業績]": 1,  # 同时命中两档，取靠前的
    "公告及通告 - [股份計劃]": None,
    "通函 - [主要交易]": None,
    "翌日披露報表 - [股份購回]": None,
    "月報表": None,
    "委任代表表格": None,
    "(取消 - 標題已被取代及更換) 公告及通告 - [內幕消息]": None,
    "(修改後標題) 公告及通告 - [內幕消息]": 1,
    "公告及通告 - [更換董事或重要行政職能或職責的變更 ... 更多 公告及通告 - [內幕消息]": 1,  # 标题过长被网站截断
}


def tier_of(cat):
    never = re.compile("^(" + "|".join(re.escape(n) for n in dt.HKEX_NEVER) + ")")
    if never.search(cat):
        return None
    for t in range(len(dt.HKEX_TIERS)):
        if re.search(dt.hkex_tier_pattern(t), cat):
            return t
    return None


def test_categories_map_to_tiers():
    for cat, want in CATS.items():
        assert tier_of(cat) == want, cat


def test_claim_order_others_then_annual_then_other_tiers(monkeypatch):
    calls = []
    monkeypatch.setattr(dt, "_claim_plain", lambda c, s, r, seen: calls.append(("plain", tuple(s))))
    monkeypatch.setattr(dt, "_claim_hkex", lambda c, s, r, seen, tier: calls.append(("hk", tuple(s), tier)))
    assert dt._claim(None, ["nmpa", "hkex", "hkex_reports"], 3600, []) is None
    assert calls == [("plain", ("nmpa",)), ("hk", ("hkex", "hkex_reports"), 0), ("hk", ("hkex", "hkex_reports"), 1),
                     ("hk", ("hkex", "hkex_reports"), 2)]


def test_other_source_row_wins_and_hkex_only_source_skips_plain(monkeypatch):
    calls = []
    monkeypatch.setattr(dt, "_claim_plain", lambda c, s, r, seen: calls.append("plain") or {"version_id": "x"})
    monkeypatch.setattr(dt, "_claim_hkex", lambda *a: calls.append("hk"))
    assert dt._claim(None, ["nmpa", "hkex"], 3600, []) == {"version_id": "x"} and calls == ["plain"]
    calls.clear()
    monkeypatch.setattr(dt, "_claim_plain", lambda *a: calls.append("plain"))
    monkeypatch.setattr(dt, "_claim_hkex", lambda c, s, r, seen, tier: calls.append(("hk", tier)) or ({"version_id": "y"} if tier == 0 else None))
    assert dt._claim(None, ["hkex"], 3600, []) == {"version_id": "y"} and calls == [("hk", 0)]
    calls.clear()
    assert dt._claim(None, ["nmpa"], 3600, []) is None  # 没有港交所来源时不碰港交所
    assert not any(isinstance(c, tuple) for c in calls)
