"""
openFDA API 分页基础函数。
所有 openFDA 端点共用同一套分页机制，在这里统一实现。

两种分页模式：
- search_after（推荐）：通过响应的 Link 头获取下一页，无记录数限制。
  需在 api_cfg 中设置 sort 字段，如 "sort": "effective_time:asc"。
- skip/limit（传统）：受 openFDA 25000 skip 硬限制，适合小批量数据。
"""

import re
from typing import Iterator

import httpx
from loguru import logger

from fetch import transport
from store.record_models import FabricError

OPENFDA_BASE = "https://api.fda.gov"
PAGE_SIZE = 100
MAX_SKIP = 25000
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def _page_url(base_url, params) -> str:
    """第一页的完整接口地址（续读位置记它；不带 api_key：密钥在发请求时才加，见 fetch.transport.get，环境变量 DATAFABRIC_OPENFDA_KEY）。"""
    return str(httpx.URL(base_url).copy_merge_params(params))


def strip_api_key(url: str) -> str:
    """去掉接口地址里的 api_key 参数：续读位置和进度里不留密钥（openFDA 的 Link 头可能把请求里的密钥原样带回来）。"""
    return re.sub(r"([?&])api_key=[^&]*&?", lambda found: found.group(1), url).rstrip("?&")


def _get_page(url, endpoint, fetched, *, params=None, end_on_404=False):
    """读一页。HTTP 错误和网络异常都抛 FabricError（写明原因），运行记为失败；以前是记一行日志、当作读到底。
    end_on_404：skip 翻页时 openFDA 翻过最后一页回 404，这时返回 None 表示读完了。"""
    transport.note_list()  # 接口请求（回执的 list_requests）
    try:
        resp = transport.get(url, params, timeout=30, cap=32 * 1024 * 1024)
        resp.raise_for_status()
        return resp
    except httpx.HTTPStatusError as e:
        if end_on_404 and e.response.status_code == 404:
            return None
        reason = f"HTTP {e.response.status_code}"
    except httpx.HTTPError as e:  # 超时、连接失败等
        reason = type(e).__name__
    raise FabricError("source_read_failed", f"openFDA 读取失败：{endpoint} {reason}（已读 {fetched} 条，不当作读到底）")


def iter_openfda(api_cfg: dict) -> Iterator[dict]:
    """
    通用 openFDA 分页拉取。
    api_cfg 来自站点配置的 "api" 字段，需包含：
      - endpoint:    如 "/drug/enforcement.json"
      - search:      查询字符串，空则拉全量
      - max_records: 最多拉取条数，0 = 全量
      - sort:       （可选）排序字段，如 "effective_time:asc"。
                    设置后走 search_after 深分页，绕过 25000 限制。
      - resume_url:  （可选）续读：直接取这个接口地址（上一段记下的那一页），不重放前面的页
      - progress:    （可选）字典；每取到一页，把这一页的接口地址写进 progress["url"]，读取方据此记续读位置
      - gate:        （可选）函数；去取下一页之前先调一次 gate(下一页的地址)，额度用完它就抛 Stop，不发这个请求
    """
    sort = api_cfg.get("sort")
    if sort:
        yield from _iter_search_after(api_cfg)
    else:
        yield from _iter_skip(api_cfg)


# ── search_after 深分页（无记录数限制）────────────────────────────────

def _iter_search_after(api_cfg: dict) -> Iterator[dict]:
    """通过 Link 头的 search_after 参数无限深分页。"""
    endpoint = api_cfg["endpoint"]
    search = api_cfg.get("search", "")
    max_records = api_cfg.get("max_records", 0)
    sort = api_cfg["sort"]

    base_url = f"{OPENFDA_BASE}{endpoint}"
    params = {"limit": PAGE_SIZE, "sort": sort}
    if search:
        params["search"] = search

    url = api_cfg.get("resume_url")  # None = 首次请求用 base_url+params
    progress, gate = api_cfg.get("progress"), api_cfg.get("gate")
    fetched = 0

    while True:
        if url:
            resp = _get_page(url, endpoint, fetched)
        else:
            resp = _get_page(base_url, endpoint, fetched, params=params)
        if progress is not None:
            progress["url"] = url or _page_url(base_url, params)

        data = resp.json()
        results = data.get("results", [])
        total = data.get("meta", {}).get("results", {}).get("total", 0)

        if not results:
            break

        for record in results:
            yield record
            fetched += 1
            if max_records > 0 and fetched >= max_records:
                return

        logger.info(f"[openFDA] {endpoint} | 已拉取 {fetched}/{total} 条")

        if max_records > 0 and fetched >= max_records:
            break

        # 从 Link 头提取下一页 URL
        link_header = resp.headers.get("Link", "")
        match = NEXT_LINK_RE.search(link_header)
        if match:
            url = strip_api_key(match.group(1))  # 下一页的地址不带密钥；取这一页时由 transport.get 再加
            if gate:
                gate(url)  # 额度已满就停在这里，续读位置是下一页的地址
        else:
            break



# ── skip-based 分页（受 25000 限制）──────────────────────────────────

def _iter_skip(api_cfg: dict) -> Iterator[dict]:
    endpoint = api_cfg.get("endpoint", "")
    search = api_cfg.get("search", "")
    max_records = api_cfg.get("max_records", 0)

    url = f"{OPENFDA_BASE}{endpoint}"
    fetched = 0
    skip = 0

    while True:
        limit = PAGE_SIZE
        if max_records > 0:
            remaining = max_records - fetched
            if remaining <= 0:
                break
            limit = min(PAGE_SIZE, remaining)

        if skip >= MAX_SKIP:
            logger.warning(
                f"[openFDA] skip={skip} 已达硬限制 {MAX_SKIP}，"
                "设置 sort 字段可用 search_after 深分页拉取全量"
            )
            break

        params: dict = {"limit": limit, "skip": skip}
        if search:
            params["search"] = search

        resp = _get_page(url, endpoint, fetched, params=params, end_on_404=True)
        if resp is None:
            logger.info(f"[openFDA] 分页结束（404）: skip={skip}")
            break

        data = resp.json()
        results = data.get("results", [])
        total = data.get("meta", {}).get("results", {}).get("total", 0)

        if not results:
            break

        for record in results:
            yield record
            fetched += 1

        logger.info(f"[openFDA] {endpoint} | 已拉取 {fetched}/{total} 条")

        if fetched >= total or (max_records > 0 and fetched >= max_records):
            break

        skip += len(results)
