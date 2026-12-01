from fetch.extractors.cde import extract_cde_detail

SITE_KEY = "cde_hymlj"

CONFIG = {
    # ── 爬虫参数 ──
    "name": "国家药品审评中心-化学药品目录集",
    "url_pattern": "cde.org.cn",
    "start_urls": [
        "https://www.cde.org.cn/hymlj/listpage/9cd8db3b7530c6fa0c86485e563f93c7",
    ],
    "max_pages": 260,
    # 每页条数：控件里有 10 到 90 九档，读之前先选 90（12-01 真站共 18068 条，约 201 页）；续读位置里的页码按每页 90 条算
    "page_size": 90,
    "select_page_size": "90",
    "page_sizes": [10, 20, 30, 40, 50, 60, 70, 80, 90],  # 控件里的档（12-01 实测），补漏（--fill，M39-R12）换档用
    # 分页控件上的“共 N 条”（fetch.pagination 读它，写进回执的 source_total）
    "total_selector": ".layui-laypage",

    # ── 列表页解析 ──
    # 列表是 layui 数据表，每行一个药品，药名是详情页链接（/hymlj/detailPage/<32 位十六进制>）
    "wait_selector": "tbody a[href*='detailPage']",
    "list_item_selector": "tbody a[href*='detailPage']",
    "entry_selector": ".layui-table-body tbody tr",  # 每一行都要有去处（存了、跳过、读不到，M39-R9）

    # ── 翻页配置 ──
    "pagination": {
        "type": "js_click",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },

    # ── 详情页解析 ──
    # 详情页的字段表（table.drug-lists）由页面脚本再要一次数据填进去：等药名和批准文号两格有字再读。
    # 没有正文、没有附件（说明书、审评报告的下载链接只记有无，不下载）。
    "detail_extractor": extract_cde_detail,
    "detail_wait_selector": "table.drug-lists td#ypmc:not(:empty)",
}
