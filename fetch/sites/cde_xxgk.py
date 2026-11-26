from datetime import date

from fetch.extractors import cde_lists

SITE_KEY = "cde_xxgk"

_BASE = "https://www.cde.org.cn/main/xxgk/listpage/"
_ACCEPTANCE = _BASE + "9f9c74c73e0f8f56a8bfbc646055026d"     # 受理品种信息
_IMPLIED = _BASE + "4b5255eb0a84820cef4ca3e8b6bbe20c"        # 临床试验默示许可

# 受理品种按年度读：页面默认是今年（日常刷新读这个入口）；往年各一个入口（网址带 #年度），历史回填一个一个读。
# 不选“全部”：站点按全部年度查要 20 秒以上才回（2026-11-24 实测），压对方的库。
_YEARS = ["2015及以前", *map(str, range(2016, date.today().year))]
_ACCEPTANCE_SPEC = {"name": "受理品种信息", "api": "getMenuListHc", "extra": cde_lists.normalized, "row": cde_lists.acceptance_row}

CONFIG = {
    # ── 爬虫参数 ──
    "name": "国家药品审评中心-信息公开",
    "url_pattern": "cde.org.cn",
    # 读页面自己要回的列表数据，一行一条记录（fetch/json_list.py，2026-11-24 起；以前读表格文字，续读要从第 1 页重放，
    # 只能配 10 页，受理品种一天约 86 行，停几天就漏）。从新到旧读，连续 3 行已存且没变就停；历史用 ops/backfill_source.py。
    "source_type": "json_list",
    "start_urls": [_ACCEPTANCE, _IMPLIED, *(f"{_ACCEPTANCE}#{year}" for year in _YEARS)],
    "max_pages": 1000,  # 每页 50 行；受理品种一年约 2 万行，默示许可共约 2.6 万行
    "pagination": {
        "type": "json_list",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },
    "json_lists": {
        _ACCEPTANCE: _ACCEPTANCE_SPEC,
        **{f"{_ACCEPTANCE}#{year}": {**_ACCEPTANCE_SPEC, "selects": {0: year}} for year in _YEARS},
        _IMPLIED: {"name": "临床试验默示许可", "api": "getCliniCalList", "extra": cde_lists.implied_license_extra,
                   "row": cde_lists.implied_license_row},
    },
}
