"""bioRxiv / medRxiv 预印本（官方接口 api.biorxiv.org，两个站一个读法）：标题 + 摘要，不抓全文。

接口按日期区间给出当天新发和改版的预印本，一页 30 条、旧的在前。定时刷新要从新到旧，所以从今天往回一天一天读，
每天读完整天再倒过来给；连续读到已存的就停（fetch/windows.py），最多回看 days 天。一篇预印本（DOI）一条记录，
改版（v2、v3）是这条记录的新版本。medRxiv 见 fetch/sites/medrxiv.py（同一个函数，server 不同）。

续读：公共读法没有给这个函数可恢复的游标，每一段都从头重放到续读位置（按“已给出第几条”数）。重放要把前面各天的页面
重新请求一遍，位置越往后越慢，超过一段的时限（120 秒）就停在原地、位置不前进（no_progress，2026-12-01 bioRxiv 读 5 段、
medRxiv 读 4 段后卡住）。所以每天读下来的页面按 cache_seconds 缓存在磁盘上：同一个周期里各段重放读缓存，不再请求，
而且各段看到的是同一份快照，位置对得上。
"""
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetch import transport
from fetch.api_fields import record

SITE_KEY = "biorxiv"
# 文献收紧（2026-12-02，产品裁定）：bioRxiv 用排除法，这些类目不收，其余都留；medRxiv 全留。
# 拼写以接口 details 返回的 category 字段为准（小写），2026-12-02 对库里最近一周的稿核过；比较时转小写。
EXCLUDED_CATEGORIES = ("animal behavior and cognition", "ecology", "evolutionary biology", "plant biology", "zoology",
                       "paleontology", "scientific communication and education")
API = "https://api.biorxiv.org/details/{server}/{day}/{day}/{cursor}/json"


def _cache_file(api, day):
    if not api.get("cache_seconds"):
        return None
    folder = Path(api.get("cache_dir") or Path(tempfile.gettempdir()) / "fabric-openrxiv-days")
    return folder / f"{api['server']}-{day}.json"


def _cached(path, seconds):
    """缓存里这一天的条目；没有、过期、坏了都是 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - data["fetched"] <= seconds and isinstance(data["papers"], list):
            return data["papers"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _keep(path, papers):
    """存缓存（先写临时文件再改名，读的人不会看到半份）；存不下不影响读取。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({"fetched": time.time(), "papers": papers}, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass


def _day(api, day):
    """这一天的全部条目（接口的顺序）；api 里配了 cache_seconds 就先看缓存。"""
    path = _cache_file(api, day)
    if path and (kept := _cached(path, api["cache_seconds"])) is not None:
        return kept
    papers = _fetch_day(api["server"], day)
    if path:
        _keep(path, papers)
    return papers


def _fetch_day(server, day):
    papers, total = [], None
    while total is None or len(papers) < total:
        response = transport.get(API.format(server=server, day=day, cursor=len(papers)), timeout=30)
        response.raise_for_status()
        data = response.json()
        batch = data.get("collection") or []
        total = int(((data.get("messages") or [{}])[0]).get("total") or 0)
        if not batch:
            break
        papers += batch
    return papers


def iter_openrxiv(api):
    """从今天往回，一天一天给出预印本（新的在前）；同一篇在这次读取里只给最新的一版。"""
    server, seen = api["server"], set()
    excluded = {c.lower() for c in api.get("exclude_categories") or ()}
    today = datetime.now(timezone.utc).date()
    for back in range(api.get("days", 14)):
        for paper in reversed(_day(api, (today - timedelta(days=back)).isoformat())):
            doi = paper.get("doi")
            if not doi or doi in seen:
                continue
            seen.add(doi)
            if (paper.get("category") or "").strip().lower() in excluded:
                continue  # 已入库的旧稿不删，只是以后不再收这几个类目
            title, abstract = " ".join((paper.get("title") or "").split()), (paper.get("abstract") or "").strip()
            yield record(
                server, doi, title, paper.get("date"), f"# {title}\n\n{abstract}",
                f"https://www.{server}.org/content/{doi}v{paper.get('version') or 1}",
                category="预印本", summary=abstract,
                extra={k: paper.get(k) for k in ("doi", "version", "category", "authors", "license", "type",
                                                 "author_corresponding_institution", "published")})


CONFIG = {
    "name": "bioRxiv",
    "source_type": "api",
    "url_pattern": "biorxiv.org",
    "api": {"server": "biorxiv", "days": 14, "cache_seconds": 4 * 3600, "exclude_categories": EXCLUDED_CATEGORIES},
    "api_fetcher": iter_openrxiv,
}
