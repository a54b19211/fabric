"""SEC EDGAR 的 8-K 和 6-K（临时公告；外国发行人报 6-K，修订件 8-K/A、6-K/A 也采）：和定期报告同一个读取函数
（fetch/sites/sec_filings.py），另取附件 EX-99（新闻稿）。2024-01-01 起；回填每家读全部，日常每家最新 5 份。"""
from fetch.sites.sec_filings import iter_sec_filings

SITE_KEY = "sec_8k"

CONFIG = {
    "name": "SEC EDGAR 临时公告（8-K、6-K）",
    "source_type": "api",
    "url_pattern": "sec.gov",
    "by_group": True,
    "api": {"site": SITE_KEY, "forms": ["8-K", "6-K"], "since": "2024-01-01", "exhibits": True, "per_company": 5,
            "cache_seconds": 4 * 3600},
    "api_fetcher": iter_sec_filings,
}
