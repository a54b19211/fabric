"""整份文件的读法：官方每天或每月放一份整份文件（ZIP 里是分隔符文本表，或一个 JSON），一次请求取下来，
解开后一条一条交出。用于 Drugs@FDA、橙皮书的整份文件和 EMA 的 JSON 数据文件（fetch/sites 下对应的站点配置）。

只取官方入口列在页面上的文件；响应超过 cap 字节就放弃（transport.get 会抛 ValueError）。取不到、解不开都抛 FabricError
（写明原因），运行记为失败，不当作读到底。
"""
import io
import json
import time
import zipfile
from collections import defaultdict

from fetch import transport
from store.record_models import FabricError

UA = {"User-Agent": "DataFabric-Research (academic, non-commercial)"}
# 一次读取最多 100 条，整份文件几千到几万条要分很多段，每一段都重放前面的条目（fetch.site_crawler._site_results）：
# 同一个进程里 CACHE_SECONDS 秒内同一个网址不重复取，一次回填只下载一次（不在磁盘上留文件）
CACHE_SECONDS = 900
_CACHE: dict[str, tuple[float, bytes]] = {}


def fetch_bytes(url: str, label: str, *, cap: int = 64 * 1024 * 1024) -> bytes:
    """整份文件一个请求；CACHE_SECONDS 内同一个网址直接用内存里的那一份。"""
    held = _CACHE.get(url)
    if held and time.monotonic() - held[0] < CACHE_SECONDS:
        return held[1]
    transport.note_list()
    try:
        response = transport.get(url, timeout=120, cap=cap, headers=UA)
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 -- 任何读取失败都要写明是哪份文件
        raise FabricError("source_read_failed", f"{label} 整份文件读取失败：{type(exc).__name__}") from exc
    _CACHE.clear()  # 只留最近一份，内存不涨
    _CACHE[url] = (time.monotonic(), response.content)
    return response.content


def decode(raw: bytes) -> str:
    """官方文本表多为 Windows-1252；先试 UTF-8，不行用 cp1252（不丢字）。"""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def read_zip_tables(content: bytes, delimiter: str, label: str) -> dict[str, list[dict]]:
    """ZIP 里每个 .txt 一张表：{小写文件名（不带 .txt）: [{列名: 值}]}；第一行是列名；整行为空的跳过。"""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise FabricError("source_read_failed", f"{label} 不是有效的 ZIP 文件") from exc
    tables = {}
    for info in archive.infolist():
        name = info.filename.rsplit("/", 1)[-1]
        if not name.lower().endswith(".txt"):
            continue
        lines = decode(archive.read(info)).splitlines()
        if not lines:
            continue
        header = [cell.strip() for cell in lines[0].split(delimiter)]
        rows = []
        for line in lines[1:]:
            if not line.strip():
                continue
            cells = line.split(delimiter)
            rows.append({column: (cells[i].strip() if i < len(cells) else "") for i, column in enumerate(header)})
        tables[name[:-4].lower()] = rows
    return tables


def need_columns(table: list[dict], columns, label: str):
    """表里要有这些列，没有就是官方改了格式：报错，不悄悄读成空。"""
    if table and not set(columns) <= set(table[0]):
        raise FabricError("source_read_failed", f"{label} 缺列 {sorted(set(columns) - set(table[0]))}（官方文件格式变了？）")


def group_by(rows: list[dict], key) -> dict:
    grouped = defaultdict(list)
    for row in rows:
        grouped[key(row)].append(row)
    return grouped


def read_json_file(url: str, label: str) -> tuple[dict, list]:
    """JSON 整份文件 → (meta, data 数组)。"""
    raw = fetch_bytes(url, label)
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        _CACHE.pop(url, None)  # 对方回的是限流页之类的 HTML，不留着
        raise FabricError("source_read_failed", f"{label} 不是有效的 JSON（对方可能回了限流页）") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        _CACHE.pop(url, None)
        raise FabricError("source_read_failed", f"{label} 没有 data 数组（官方格式变了？）")
    return doc.get("meta") or {}, doc["data"]
