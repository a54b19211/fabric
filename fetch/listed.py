"""上市药企名单的读取：港交所、SEC、巨潮三个采集器的公司清单都从这里取，一处（M47-S5）。

名单文件 fetch/sites/listed_companies.json 由 M46 的 ops/sync_listed.py 生成（带名单版本号）。环境变量
DATAFABRIC_LISTED_COMPANIES 给了就读它指的文件（自测用的测试名单，不进仓库）。
文件不在时：港交所退回写死的 183 家（fetch/sites/hkex_pharma_list_auto.py），SEC 退回写死的代码（fetch/sites/sec_filings.py）；
巨潮没有退路，没有名单就抛 listed_missing，不静默读 0 家。
名单到了以后格式不同，只改这一个文件。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from store.record_models import FabricError

PATH = Path(__file__).with_name("sites") / "listed_companies.json"
ENV = "DATAFABRIC_LISTED_COMPANIES"
BUILTIN = "builtin"


def path() -> Path:
    given = (os.environ.get(ENV) or "").strip()
    return Path(given) if given else PATH


def load() -> dict | None:
    """名单文件的内容；文件不在是 None。"""
    where = path()
    if not where.exists():
        return None
    return json.loads(where.read_text(encoding="utf-8"))


def version() -> str:
    data = load()
    return str(data.get("version") or "unversioned") if data else BUILTIN


def hkex_companies() -> list[dict]:
    """港交所公司：每项至少 code、name、stock_id；按 code 排序（续读位置是第几家，顺序要稳）。"""
    data = load()
    if data and data.get("hkex"):
        rows = [dict(row) for row in data["hkex"]]
    else:
        from fetch.sites.hkex_pharma_list_auto import PHARMA_COMPANIES

        rows = [dict(row) for row in PHARMA_COMPANIES]
    return sorted(rows, key=lambda row: str(row["code"]))


def sec_companies() -> list[dict]:
    """SEC 公司：[{"ticker", "cik"}]，cik 没有就是 None（读取时再从 company_tickers.json 换）。
    名单里写字符串（代码）或带 ticker、cik 的字典都认。"""
    data = load()
    if data and data.get("sec"):
        given = list(data["sec"])
    else:
        from fetch.sites.sec_filings import TICKERS

        given = list(TICKERS)
    rows = []
    for item in given:
        if isinstance(item, dict):
            rows.append({"ticker": str(item.get("ticker") or item.get("code")), "cik": item.get("cik")})
        else:
            rows.append({"ticker": str(item), "cik": None})
    return sorted(rows, key=lambda row: row["ticker"])


def cninfo_companies() -> list[dict]:
    """巨潮公司（M50）：名单里 exchange 是 SSE、SZSE 的；没有名单文件或没有 cninfo 一段就抛 listed_missing。"""
    data = load()
    if not data or not data.get("cninfo"):
        raise FabricError("listed_missing", "没有上市药企名单（fetch/sites/listed_companies.json 或 " + ENV + "），巨潮不读")
    rows = [dict(row) for row in data["cninfo"] if row.get("exchange", "SSE") in ("SSE", "SZSE")]
    return sorted(rows, key=lambda row: str(row["code"]))
