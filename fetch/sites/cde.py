from fetch.extractors.cde import extract_cde_detail

SITE_KEY = "cde"

CONFIG = {
    # ── 爬虫参数 ──
    "name": "国家药品审评中心",
    "url_pattern": "cde.org.cn",
    "start_urls": [
        "https://www.cde.org.cn/main/news/listpage/545cf855a50574699b46b26bcb165f32",     # 新闻中心 / 政务新闻
        "https://www.cde.org.cn/main/news/listpage/3cc45b396497b598341ce3af000490e5",     # 新闻中心 / 工作动态
        "https://www.cde.org.cn/main/policy/listpage/9f9c74c73e0f8f56a8bfbc646055026d",   # 政策法规
        "https://www.cde.org.cn/main/xxgk/listpage/28a50ba4229862e29ebdf9765b5412ad",     # 信息公开 / 其他公开信息
    ],
    "max_pages": 200,
    # 每页条数：读之前先用分页控件的“每页条数”下拉选 50（fetch.pagination 的 JsClickDriver，select_page_size），不选默认每页 10 条，翻页多五倍。
    # 续读位置里的页码是按每页 50 条的页，所以读取时先选 50 再跳页。
    "page_size": 50,  # 核过（11-27 真站：每页 50 条，工作动态共 3807 条、77 页）
    "select_page_size": "50",
    # 分页控件上的“共 N 条”（fetch.pagination 读它，写进回执的 source_total）
    "total_selector": ".layui-laypage",

    # ── 列表页解析 ──
    "wait_selector": "div.news_item",
    # 条目元素：列表上的每个条目都要有去处（存了、跳过、读不到，M39-R9）。条目里有认识的链接就读；没有认识的：别站的链接记跳过，本站但
    # 链接样式不认识的、条目里找不到链接的记读不到（整栏都采，没有“不采的子栏”）
    "entry_selector": "div.news_item",
    # 页面「每页条数」控件里的档（2026-11-27 实测 10/20/30/40/50）；补漏（ops/recollect.py --fill，M39-R12）换档用
    "page_sizes": [10, 20, 30, 40, 50],
    # 新闻中心的条目链到 viewInfoCommon，图片新闻链到 /main/newspic/view/（详情页是同一种正文区）；政策法规的条目链到
    # /main/policy/view/…（还有 regulatview、zcjdview），有的条目直接链到药监局、市场监管总局的网站，不是本站页面，不取
    # 还有一种 /ichWeb/news/getNewsDetail/2/<32 位>/3（ICH 栏目转来的新闻，2026-12-01 工作动态有 3 条）
    "list_item_selector": ("div.news_item a[href*='viewInfoCommon'], div.news_item a[href^='/main/newspic/view/'], "
                           "div.news_item a[href*='/ichWeb/news/getNewsDetail/'], "
                           "div.news_item a.right_default[href^='/main/policy/']"),

    # ── 翻页配置 ──
    "pagination": {
        "type": "js_click",
        "next_btn_selector": "a.layui-laypage-next:not(.layui-disabled)",
    },

    # ── 详情页解析 ──
    # 详情页先回一个 202 的脚本挑战页，要等正文区出来再读。等的就是提取函数读的正文区（新版 / 旧版两种写法），
    # 不等外面的框（原采集层 11-13 修正；2026-11-14 实测新版页正文区和框同时出现，读到的一样）。
    "detail_extractor": extract_cde_detail,
    # 附件记录带所属页面的标题、日期；进知识库时附件开头写“附件名（所属页面：标题，发布日期：…）”
    "attachments_inherit_parent": True,
    "attachment_parent_label": "所属页面",
    "detail_wait_selector": "div.new_detail_content, div.new_detail_content_old",
}
