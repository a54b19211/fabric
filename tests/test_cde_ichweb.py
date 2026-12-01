"""药审中心工作动态列表：条目链接的 /ichWeb/news/getNewsDetail/2/<32 位>/3 写法也认（12-01 夜里 cde-work 有 3 条因此没读到）。不连库、不出网。"""

from scrapling.parser import Selector

from fetch.site_profiles import SITE_PROFILES

ICH = "/ichWeb/news/getNewsDetail/2/f007777c24814332887c28302f282880/3"
PAGE = (
    "<div class=news_item><a href=/main/news/viewInfoCommon/12842c9b5ced9beeebcca67100a11610>新闻</a></div>"
    f"<div class=news_item><a href={ICH}>ICH 新闻</a></div>"
    f"<div class=news_item><a href=https://www.cde.org.cn{ICH}>绝对写法</a></div>"
    "<div class=news_item><a href=https://www.nmpa.gov.cn/xxgk/a.html>别站</a></div>")


def test_list_selector_takes_the_ichweb_detail_link_in_both_spellings_and_still_refuses_other_sites():
    hrefs = [a.attrib["href"] for a in Selector(PAGE).css(SITE_PROFILES["cde"]["list_item_selector"])]
    assert hrefs == ["/main/news/viewInfoCommon/12842c9b5ced9beeebcca67100a11610", ICH, "https://www.cde.org.cn" + ICH]
