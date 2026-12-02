"""自部署 MinerU（PDF / Office → Markdown）的最小客户端：一个文件 POST 到 <base>/file_parse。地址由调用方给
（clean/attachment_parse.py · mineru_base：DATAFABRIC_MINERU_URL）。云端 MinerU 在 clean/mineru_cloud.py。

全局单路（12-02）：内网那台 MinerU 和自建大模型共用一张显卡，只剩十几 GB 显存，本机所有进程同一时间只许一个请求在途：
发请求前拿同一个文件锁（DATAFABRIC_MINERU_LOCK，默认 ~/.local/state/datafabric/mineru_local.lock，flock 排他、拿不到就等）。
DATAFABRIC_MINERU_WAIT_IDLE=秒数（ocr 通道用）：发之前再看服务端 /health，别处的请求还在算（processing/queued 不为 0）就等，
等满这么多秒还忙就不发、记 unavailable——别的机器上的程序也可能在用这台 MinerU，锁只管得住本机。
连不上、超时、服务端 5xx 另带 "unavailable": True（不是这个文件的问题，调用方可以停下，不把文件记成失败）。"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path

import httpx
from loguru import logger

_MIME_MAP = {
    ".pdf":  "application/pdf",
    ".doc":  "application/pdf",   # MinerU 服务端只认 application/pdf，强制覆盖
    # 自部署 MinerU 3.4 原生解析 docx（11-04 实测），按真实类型发；.doc 仍不支持，由加工层另走云端或转 PDF
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls":  "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@contextlib.contextmanager
def single_flight():
    """本机所有进程共用的自部署 MinerU 锁：同一时间只有一个请求在途。"""
    path = Path(os.environ.get("DATAFABRIC_MINERU_LOCK")
                or Path.home() / ".local/state/datafabric/mineru_local.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def server_idle(base: str, wait_seconds: float, *, sleep=time.sleep, now=time.monotonic) -> bool:
    """服务端没有在算、也没有排队的请求就返回 True；忙就每 10 秒再看一次，等满 wait_seconds 还忙返回 False。"""
    deadline = now() + wait_seconds
    while True:
        health = httpx.get(f"{base}/health", timeout=10).json()
        if not health.get("processing_tasks") and not health.get("queued_tasks"):
            return True
        if now() >= deadline:
            return False
        sleep(10)


def parse(file_path: str, *, base: str, content_list: bool = False, timeout: float = 300) -> dict:
    """按文件扩展名选 MIME type 发给 MinerU 的 /file_parse，返回 {markdown, success, error}（content_list=True 另带
    每个内容块的页码）。支持 .pdf / .doc / .docx / .xls / .xlsx。"""
    base = base.rstrip("/")
    path_obj = Path(file_path)
    fname = path_obj.name
    mime = _MIME_MAP.get(path_obj.suffix.lower(), "application/octet-stream")
    logger.info(f"[MinerU] 同步解析: {file_path} (mime={mime})")
    try:
        with open(file_path, "rb") as f, single_flight():
            wait = float(os.environ.get("DATAFABRIC_MINERU_WAIT_IDLE") or 0)
            if wait and not server_idle(base, wait):
                return {"markdown": "", "success": False, "error": "server_busy", "unavailable": True}
            resp = httpx.post(
                f"{base}/file_parse",
                files=[("files", (fname, f, mime))],
                # content_list 给出每个内容块的页码（page_idx），加工层用它做定位
                data={"return_md": "true", "backend": "pipeline",
                      **({"return_content_list": "true"} if content_list else {})},
                timeout=timeout,
            )
        resp.raise_for_status()
        markdown, blocks = _answer(resp.json())
        if not markdown:
            return {"markdown": "", "success": False, "error": f"响应中未找到 markdown 内容，原始响应: {resp.text[:300]}"}
        logger.info(f"[MinerU] 解析完成，Markdown 长度: {len(markdown)}")
        out = {"markdown": markdown, "success": True, "error": ""}
        if content_list:
            out["content_list"] = blocks if isinstance(blocks, list) else None
        return out
    except Exception as e:
        return _failure(e)


def _answer(data) -> tuple[str, object]:
    """响应 → (markdown, content_list)；几种返回形状都认。"""
    markdown, blocks = "", None
    if isinstance(data, dict):
        results = data.get("results", {})
        if isinstance(results, dict) and results:
            first = next(iter(results.values()))
            markdown = first.get("md_content") or first.get("md") or first.get("markdown") or ""
            blocks = first.get("content_list")
            if isinstance(blocks, str):
                blocks = json.loads(blocks)
        if not markdown:
            markdown = data.get("md_content") or data.get("md") or data.get("markdown") or ""
    elif isinstance(data, list) and data:
        markdown = data[0].get("md_content") or data[0].get("md") or data[0].get("markdown") or ""
    elif isinstance(data, str):
        markdown = data
    return markdown, blocks


def _failure(e: Exception) -> dict:
    """调用失败的结果；连不上、超时、服务端 5xx 另带 unavailable（不是这个文件的问题）。"""
    logger.error(f"[MinerU] 调用异常: {type(e).__name__}")
    out = {"markdown": "", "success": False, "error": type(e).__name__ + ":" + str(e)[:120]}
    status = getattr(getattr(e, "response", None), "status_code", 0) or 0
    if isinstance(e, httpx.TransportError) or status >= 500:
        out["unavailable"] = True
    return out
