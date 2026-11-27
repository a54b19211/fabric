from fetch.extractors.cde import extract_cde_detail

SITE_KEY = "cde_zdyz"

CONFIG = {
    # ── 爬虫参数 ──
    "name": "药品审评中心-指导原则",
    "url_pattern": "cde.org.cn",
    "start_urls": [
        "https://www.cde.org.cn/zdyz/listpage/9cd8db3b7530c6fa0c86485e563f93c7",
    ],
    "max_pages": 100,
    "page_size": 10,  # 每页条数，核过（11-26 真站 655 条、66 页，官方(15)）；ops/read_leg.py 的 --at 用它换算成第几页，续读不靠它
    # 分页控件上的“共 N 条”（fetch.pagination 读它，写进回执的 source_total）
    "total_selector": ".layui-laypage",

    # ── 列表页解析 ──
    # 列表是一张表，每行一份指导原则，标题就是详情页链接（/zdyz/domesticinfopage?zdyzIdCODE=…）；
    # 页面上还有别的表，所以按链接地址选，不按“第几张表”选。
    "wait_selector": "tbody a[href*='domesticinfopage']",
    "list_item_selector": "tbody a[href*='domesticinfopage']",
    # 条目元素：列表的一行（页面上还有别的表，这个是 layui 数据表的主体）；条目里没有认识的链接、没有链接的记读不到（M39-R9，整栏都采）
    "entry_selector": ".layui-table-body tbody tr",
    "page_sizes": [10, 20, 30, 40, 50, 60, 70, 80, 90],  # 控件里的档（2026-11-27 实测 10 到 90），补漏（--fill，M39-R12）换档用；平常读的还是 10

    # ── 翻页配置 ──
    "pagination": {
        "type": "js_click",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },

    # ── 详情页解析 ──
    # 详情页是一张“名称 / 适用范围 / 版本状态 / 附件”的信息表（table.layui-table），指导原则正文在附件 PDF 里。
    "detail_extractor": extract_cde_detail,
    # 指导原则正文就是附件：开头写“附件名（所属指导原则：名称，发布日期，适用范围，专业分类，版本状态）”
    "attachments_inherit_parent": True,
    "attachment_parent_label": "所属指导原则",
    "detail_wait_selector": "table.layui-table",
}
