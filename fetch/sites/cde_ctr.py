from fetch.extractors.cde_ctr import extract_ctr_detail, list_total, list_urls

SITE_KEY = "cde_ctr"

CONFIG = {
    # ── 爬虫参数 ──
    "name": "药物临床试验登记与信息公示平台",
    "url_pattern": "chinadrugtrials.org.cn",
    # 列表：不输查询词就是全部（2026-12-01 探路：37,433 条、1,872 页、每页 20 条、从新到旧，?currentpage=N 能跳到任何一页，翻到底没有上限）。
    # 列表上的链接是脚本，详情页编号在链接的 id 属性里（list_urls）；总条数在分页栏“共 N 条记录”（list_total）。
    # 站上不执行页面脚本的程序只拿到 202 脚本检查页，所以读页面用浏览器读法（和药审中心一样，原样用，不加参数）
    "start_urls": [
        "https://www.chinadrugtrials.org.cn/clinicaltrials.searchlist.dhtml",
    ],
    "max_pages": 2600,  # 1,872 页，留出站上继续增长的余量；翻到“共 N 条记录”那一页就停（fetch.pagination）
    "page_size": 20,
    "wait_selector": "table.searchTable a[onclick*='getDetail']",
    "list_urls": list_urls,
    "list_total": list_total,

    # ── 翻页配置 ──
    "pagination": {
        "type": "url_pattern",
        "subtype": "query_param",
        "param": "currentpage",
        "start": 1,
    },

    # ── 详情页解析 ──
    # 每个标签和值按页面顺序全进正文，抽出的字段进 extra（fetch/extractors/cde_ctr.py）；页面 HTML 随原件一并存。
    # 详情页上“目前是第 N 个试验”随列表位置变，不进正文
    "detail_extractor": extract_ctr_detail,
    "detail_wait_selector": "div#accordion table.searchDetailTable",
}
