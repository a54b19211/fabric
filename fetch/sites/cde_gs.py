from fetch.extractors import cde_lists

SITE_KEY = "cde_gs"

_BASE = "https://www.cde.org.cn/main/xxgk/listpage/"
_BREAKTHROUGH = _BASE + "da6efd086c099b7fc949121166f0130c"   # 突破性治疗公示
_PRIORITY = _BASE + "2f78f372d351c6851af7431c7710a731"       # 优先审评公示
_PROTECTION = _BASE + "940f6cce8604a8bb54b2ed4a24929c50"     # 药品试验数据保护品种

CONFIG = {
    # ── 爬虫参数 ──
    "name": "国家药品审评中心-品种公示",
    "url_pattern": "cde.org.cn",
    # 读页面自己要回的列表数据，一行一条记录（fetch/json_list.py）。都是从新到旧排，连续 3 行已存且没变就停。
    # “拟纳入”页签另设一个入口（网址带 #拟公示）：公示期满进入纳入名单，同一受理号是同一条记录的新版本。
    # 异议论证结果页签不采：查询条件是个人姓名、电话。
    "source_type": "json_list",
    "start_urls": [_BREAKTHROUGH, _BREAKTHROUGH + "#拟公示", _PRIORITY, _PRIORITY + "#拟公示", _PROTECTION],
    "max_pages": 200,
    "pagination": {
        "type": "json_list",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },
    "json_lists": {
        _BREAKTHROUGH: {"name": "突破性治疗品种", "api": "getBreakthroughCureList", "extra": cde_lists.normalized, "row": cde_lists.breakthrough_row},
        _BREAKTHROUGH + "#拟公示": {"name": "突破性治疗品种", "api": "getBreakthroughCureList",
                                 "tab": "拟突破性治疗品种", "extra": cde_lists.normalized, "row": cde_lists.breakthrough_row},
        _PRIORITY: {"name": "优先审评品种", "api": "getPriorityApprovalList", "extra": cde_lists.normalized, "row": cde_lists.priority_row},
        _PRIORITY + "#拟公示": {"name": "优先审评品种", "api": "getPriorityApprovalList",
                             "tab": "拟优先审评品种公示", "extra": cde_lists.normalized, "row": cde_lists.priority_row},
        _PROTECTION: {"name": "药品试验数据保护", "api": "getYpsysjbhpzList", "extra": cde_lists.normalized, "row": cde_lists.data_protection_row},
    },
}
