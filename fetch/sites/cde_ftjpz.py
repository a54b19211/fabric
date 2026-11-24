from fetch.extractors import cde_lists

SITE_KEY = "cde_ftjpz"

_CONDITIONAL = "https://www.cde.org.cn/main/xxgk/listpage/c8d79e513a6df98adf05893281ace198"  # 附条件批准上市品种

CONFIG = {
    # ── 爬虫参数 ──
    "name": "国家药品审评中心-附条件批准品种",
    "url_pattern": "cde.org.cn",
    # 一个品种一条记录，下挂各适应症（fetch/json_list.py、fetch/extractors/cde_lists.py）。表按药名排、状态原地改，
    # 不能“遇已存就停”：每个周期整份读（约 150 个品种、每页 50 个，3 次翻页），没变的不出新版本。
    "source_type": "json_list",
    "start_urls": [_CONDITIONAL],
    "max_pages": 20,
    "pagination": {
        "type": "json_list",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },
    "json_lists": {
        _CONDITIONAL: {"name": "附条件批准上市品种", "api": "getFtjpzqdList", "extra": cde_lists.normalized, "row": cde_lists.conditional_row},
    },
}
