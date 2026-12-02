"""
Roche Media Releases 采集器（Scrapling 版）

数据源：https://www.roche.com/media/releases
采集方式：
  1. 用 StealthyFetcher 抓取列表页（支持 hash 路由分页）
     URL 格式: https://www.roche.com/media/releases#/year/{year}/page/{page}
  2. 用 StealthyFetcher 抓取详情页正文；没读到就重读一次，还不行就记为读不到（ItemUnreadable），
     这一篇不存版本（不存空正文），接着读下一篇
  3. 按年份从高到低遍历，每年按页递增，直到某页返回 0 条为止
  4. 续读按（年份、页）断点接着读；日常增量只读首页（见 iter_roche_web）
"""

import re
import time
from datetime import datetime, timezone
from typing import Iterator, Set

from loguru import logger
from scrapling.fetchers import StealthyFetcher

from fetch import transport
from fetch.extractors.dates import normalize_date
from store.record_models import FabricError, ItemUnreadable, make_uuid

RETRY_DELAY = 10.0  # 详情页第一次没读到，隔多久重读一次（秒）
# 列表页等到新闻标题（每条新闻一个）出现，内容就齐了。一年的最后一页之后没有标题，等不到就是等满 LIST_TIMEOUT（毫秒，
# 页面照常返回，解析出 0 条，这一年读完）；正常的页面 10 来秒就出现。
LIST_READY = ".teaser__title"
LIST_TIMEOUT = 30000


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _all_text(element) -> str:
    """元素里所有文字，空白合成一个空格。（.text 只取元素自己的文字，嵌套的 <a><span> 里的取不到。）"""
    return " ".join(element.get_all_text(strip=True).split())


def _clean_title(title: str) -> str:
    """移除标题末尾的日期模式。"""
    if not title:
        return ""
    pattern = r'\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s+\d{4}\s*\S*$'
    cleaned = re.sub(pattern, "", title, flags=re.IGNORECASE)
    return cleaned.strip() if len(cleaned) >= 5 else title


def _extract_raw_date(text: str) -> str:
    """从文本中提取 'Month DD, YYYY' 格式的原始日期串（不标准化）。"""
    if not text:
        return ""
    m = re.search(
        r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s+\d{4}',
        text, flags=re.IGNORECASE
    )
    return m.group(0) if m else ""


def _extract_date(text: str) -> str:
    """从文本中提取 'Month DD, YYYY' 格式的日期并标准化为 YYYY-MM-DD。"""
    return normalize_date(_extract_raw_date(text))


def _is_non_html(url: str) -> bool:
    # .xls/.xlsx 已支持 MinerU 解析，不再跳过
    skip = ('.pdf', '.doc', '.docx', '.zip', '.jpg', '.jpeg', '.png', '.gif')
    return url.lower().endswith(skip)


# ---------------------------------------------------------------------------
# 列表页解析
# ---------------------------------------------------------------------------

def _parse_list_page(page, collected_urls: Set[str], year: int, page_num: int) -> list[dict]:
    """从 Scrapling page 对象中提取新闻条目。"""
    articles = []

    items = page.css("article, div.teaser, div.news-teaser, li.news-item, .card, .release-item")
    if not items:
        # 宽泛兜底：找所有带链接的卡片容器
        items = page.find_all(lambda e: e.tag in ("article", "li") and e.css("a"))

    for item in items:
        link_el = item.css("a")[0] if item.css("a") else None
        if not link_el:
            continue
        href = link_el.attrib.get("href", "")
        if not href:
            continue
        if href.startswith("/"):
            href = "https://www.roche.com" + href
        if href in collected_urls or _is_non_html(href):
            continue
        collected_urls.add(href)

        # 标题
        title_el = (
            item.css("h3")[0] if item.css("h3") else
            item.css("h2")[0] if item.css("h2") else
            item.css(".title")[0] if item.css(".title") else
            item.css(".headline")[0] if item.css(".headline") else
            None
        )
        # 实际页面：<h3><a><span class="teaser__title">标题<span class="teaser__icon">…</span></span></a></h3>
        title = _clean_title(_all_text(title_el if title_el is not None else link_el))

        # 日期
        date_el = (
            item.css("time")[0] if item.css("time") else
            item.css(".date")[0] if item.css(".date") else
            None
        )
        pub_date = ""
        if date_el:
            pub_date = normalize_date(date_el.attrib.get("datetime", "") or date_el.text or "")
        if not pub_date:
            pub_date = _extract_date(item.get_all_text())
        if not pub_date:
            raw = _extract_raw_date(title)
            if raw:
                pub_date = normalize_date(raw)
                title = title.replace(raw, "").strip()

        articles.append({"title": title, "source_url": href, "publish_date": pub_date})

    if articles:
        logger.info(f"[Roche] 年份 {year} 第 {page_num} 页收集到 {len(articles)} 条")
    return articles


# ---------------------------------------------------------------------------
# 详情页抓取
# ---------------------------------------------------------------------------

def _fetch_detail(url: str) -> str:
    """抓取详情页正文，使用 StealthyFetcher。没读到（状态码不是 2xx、抛错、正文为空）就隔 RETRY_DELAY 秒重读一次，
    还不行就抛 ItemUnreadable：这一篇不存版本，网址和原因记进这次读取的覆盖信息。以前读不到返回空正文，
    标题照存，存成一个只有标题的版本。打开页面之前等一下站点的限速（transport.wait）。"""
    if _is_non_html(url):
        return ""

    why = ""
    for attempt in range(2):
        if attempt:
            time.sleep(RETRY_DELAY)
        transport.wait(url)
        try:
            page = StealthyFetcher.fetch(
                url,
                headless=True,
                network_idle=False,
                disable_resources=True,
                timeout=60000,
                extra_flags=transport.site_only(url),
            )
        except Exception as e:  # noqa: BLE001 -- 原因写进下面的错误
            transport.note_error()
            why = type(e).__name__ + "：" + (str(e).splitlines() or [""])[0][:120]
            continue
        transport.note_page(page)
        if not (page.status and 200 <= page.status < 300):
            why = f"HTTP {page.status}"
            continue
        body = _extract_body(page)
        if body.strip():
            return body
        why = "正文为空"
    raise ItemUnreadable(url, f"Roche 详情页读取失败（已重读一次）：{why}")


def _extract_body(page) -> str:
    """从 Scrapling page 对象提取正文文本。"""
    for sel in ("article", ".article-body", ".content", "main", ".press-release", ".news-detail"):
        els = page.css(sel)
        if els:
            text = els[0].get_all_text(ignore_tags=("script", "style"))
            if text and len(text) > 100:
                return text
    # 兜底：全页文本
    return page.get_all_text(ignore_tags=("script", "style", "nav", "footer", "header"))


def _article_record(art: dict, body: str) -> dict:
    """列表页上的一条（标题、网址、日期）加详情页正文 → 标准记录 dict。"""
    markdown = f"# {art['title']}\n\n"
    if art["publish_date"]:
        markdown += f"**Date:** {art['publish_date']}\n\n"
    markdown += f"**Source:** [{art['source_url']}]({art['source_url']})\n\n{body}"
    return {
        "uuid": make_uuid(f"roche:{art['source_url']}"),
        "title": art["title"],
        "publish_date": art["publish_date"],
        "markdown": markdown,
        "structured_data": {
            "title": art["title"],
            "publish_date": art["publish_date"],
            "source_url": art["source_url"],
            "category": "制药企业新闻",
            "manufacturer": "Roche",
        },
        "sniffed_meta": {},
        "attachment_links": [],
        "source_url": art["source_url"],
        "source_site": "roche",
        "parse_method": "scrapling_stealthy",
    }


# ---------------------------------------------------------------------------
# 主生成器
# ---------------------------------------------------------------------------

def _open_list_page(target_url: str, year: int, page_num: int):
    """打开一个列表页（等新闻标题出现）。打不开、状态码不是 2xx 都是失败，不当作“这一年读完了”。"""
    logger.debug(f"[Roche] 列表页: {target_url}")
    transport.wait(target_url)
    try:
        page = StealthyFetcher.fetch(
            target_url,
            headless=True,
            network_idle=False,  # 不等“网络空闲”（实测 23 秒），新闻标题出现就够了（13 秒）
            wait_selector=LIST_READY,
            disable_resources=True,
            timeout=LIST_TIMEOUT,
            extra_flags=transport.site_only(target_url),
        )
    except Exception as e:  # 读不到列表页是失败，不是“这一年读完了”：抛出去，运行记为失败（以前 break，被当作读到底）
        transport.note_error()
        logger.error(f"[Roche] 列表页抓取失败: {target_url} | {e}")
        raise
    transport.note_page(page)
    if not page.status or not (200 <= page.status < 300):
        raise FabricError("source_read_failed",
                           f"Roche 列表页读取失败：{year} 年第 {page_num} 页返回 HTTP {page.status}（不当作读到底）")
    return page


def _article_or_unread(art: dict):
    """读一篇的详情页：标准记录，或读不到时的 ItemUnreadable（不抛出：抛出会结束生成器）。"""
    logger.info(f"[Roche] 详情页 {art['source_url']}")
    try:
        return _article_record(art, _fetch_detail(art["source_url"]))
    except ItemUnreadable as unread:
        return unread


LIST_PAGE = re.compile(r"#/year/(\d{4})/page/(\d+)$")


def list_page_url(start_url: str, year: int, page_num: int) -> str:
    return f"{start_url}#/year/{year}/page/{page_num}"


def resume_point(resume_url, start_url):
    """续读位置里记的列表页地址 → (年份, 页)；没有、或不是这个列表的地址，返回 None（从头读）。"""
    if not resume_url or not resume_url.startswith(start_url + "#"):
        return None
    found = LIST_PAGE.search(resume_url)
    return (int(found.group(1)), int(found.group(2))) if found else None


def iter_roche_web(api_cfg: dict) -> Iterator[dict]:
    """
    主生成器：遍历年份和页码，抓取列表页，再抓取详情页正文。
    作为站点配置的 api_fetcher，由 fetch.site_crawler 逐条取用。

    续读按（年份、页）断点（2026-12-02）：站点配置写了 api_resume=link，读取方把这一段停在哪一页的列表地址
    （…#/year/2025/page/3）和页内第几条记进续读位置；下一段从 resume_url 那一页读起，不再从今年第 1 页重翻
    （以前续读要把前面读过的几百条在列表上重放一遍，每页 13 秒，重放就用完 120 秒的期限，位置不前进：no_progress）。
    每取一页之前调 gate(这一页的地址)：额度或期限用完就停在这一页的页首。progress["url"] 记正在读的这一页。
    日常增量（daily：遇到已存的就停的周期）只读首页：今年第 1 页（年初今年还没有新闻稿时读上一年的第 1 页）。
    """
    start_url = api_cfg.get("start_url", "https://www.roche.com/media/releases")
    max_articles = api_cfg.get("max_articles", 0)
    year_start = api_cfg.get("year_start") or datetime.now(timezone.utc).year  # 不写或 0 = 今年
    year_end = api_cfg.get("year_end", 2016)
    daily = bool(api_cfg.get("daily"))
    max_pages_per_year = 1 if daily else api_cfg.get("max_pages_per_year", 100)  # 日常增量只读首页
    progress, gate = api_cfg.get("progress"), api_cfg.get("gate")

    collected_urls: Set[str] = set()
    # 续读：前 resume_at 条上一段读过了，读取方会丢掉，只给占位不读详情页（有 resume_url 时从那一页的页首数）
    resume_at = api_cfg.get("resume_at") or 0
    total_yielded = position = 0
    first_year, first_page = resume_point(api_cfg.get("resume_url"), start_url) or (year_start, 1)

    for year in range(first_year, year_end - 1, -1):
        logger.info(f"[Roche] 开始处理年份: {year}")
        year_had_articles = False

        for page_num in range(first_page if year == first_year else 1, max_pages_per_year + 1):
            target_url = list_page_url(start_url, year, page_num)
            if gate:
                gate(target_url)  # 额度、期限用完就停在这一页的页首，续读位置就是这一页
            page_articles = _parse_list_page(_open_list_page(target_url, year, page_num), collected_urls, year, page_num)
            if not page_articles:
                logger.info(f"[Roche] 年份 {year} 第 {page_num} 页无新数据，跳至下一年")
                break
            year_had_articles = True
            if progress is not None:
                progress["url"] = target_url  # 读取方据此记续读位置：这一页、页内第几条

            # 列表页抓完立即逐条抓详情页并 yield
            for art in page_articles:
                position += 1
                item = _article_record(art, "") if position <= resume_at else _article_or_unread(art)
                yield item  # 读不到的一篇是 ItemUnreadable：交给读取方（fetch.site_crawler）记下，再要下一篇
                if position > resume_at and not isinstance(item, ItemUnreadable):
                    total_yielded += 1
                if max_articles > 0 and total_yielded >= max_articles:
                    return

        if daily and year_had_articles:
            break  # 日常增量：读到有新闻稿的那一年的首页就够了
