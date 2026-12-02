"""EMA 药品总表（M63）：官方每天更新两次的 JSON 数据文件（约 6.8 MB，人用和兽用在一起，category 区分），整份一个请求，
一个 EMA 产品号一条，约 40 个字段原样存。页面和雷达只用人用的（category=Human），这里都存。
入口页 https://www.ema.europa.eu/en/about-us/about-website/download-website-data-json-data-format 。新闻见 ema.py。"""
from fetch.api_fields import record
from fetch.extractors.bulk_file import _CACHE, read_json_file
from store.record_models import FabricError

SITE_KEY = "ema_medicines"
URL = "https://www.ema.europa.eu/en/documents/report/medicines-output-medicines_json-report_en.json"
LABEL = "EMA 药品总表"


def _day(item):
    """EMA 的日期是 日/月/年（05/07/2000 是 2000 年 7 月 5 日），通用日期解析会当成 月/日：这里自己转成 YYYY-MM-DD。
    取第一个有值的：首次发布、上市许可、欧盟委员会决定、意见通过。"""
    for field in ("first_published_date", "marketing_authorisation_date", "european_commission_decision_date", "opinion_adopted_date"):
        parts = (item.get(field) or "").strip()[:10].split("/")
        if len(parts) == 3 and all(p.isdigit() for p in parts) and len(parts[2]) == 4:
            return f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
    return ""


def _lines(title, item):
    return "\n".join([f"# {title}", ""] + [f"**{k}**: {v}" for k, v in item.items() if v not in ("", None)])


def _complete(url, meta, data):
    """文件自己报的条数（meta.total_records）比 data 里的多：拿到的是一份不完整的文件。12-02 01:23–01:34（UTC）三段各取到
    698,830 字节、只有 296 条（全是 2024-12 以后首次发布的），meta 却写 2,765，当时照单读完、记成读到底，库里只存了 10.7%。
    现在报读取失败（不算读到底，下一次重读），也不留这份缓存。"""
    total = meta.get("total_records")
    if isinstance(total, int) and len(data) < total:
        _CACHE.pop(url, None)
        raise FabricError("source_read_failed", f"{LABEL} 文件不完整：data 只有 {len(data)} 条，文件自己报 {total} 条")


def iter_ema_medicines(api):
    meta, data = read_json_file(api["url"], LABEL)
    _complete(api["url"], meta, data)
    for item in sorted(data, key=lambda item: item.get("ema_product_number") or ""):  # 文件里的顺序随时在变，按产品号排稳，分段读才接得上
        key = item.get("ema_product_number")
        if not key:
            continue
        title = item.get("name_of_medicine") or key
        yield record(SITE_KEY, key, title, _day(item), _lines(title, item),
                     item.get("medicine_url") or URL, category=item.get("category") or "",
                     summary=item.get("therapeutic_indication") or "",
                     extra={**item, "file_total_records": meta.get("total_records"), "file_timestamp": meta.get("timestamp")})


CONFIG = {
    "name": "EMA 药品总表（JSON 数据文件）",
    "source_type": "api",
    "url_pattern": "ema.europa.eu/en/documents/report/medicines-output-medicines",
    "api": {"url": URL},
    "api_fetcher": iter_ema_medicines,
}
