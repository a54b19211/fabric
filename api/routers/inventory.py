"""家底页读的每日快照（M55-R2）：GET /api/fabric/collection/inventory，读令牌。只读两张小表，不碰版本大表。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from api.routers.fabric import _call, require_read

router = APIRouter(prefix="/api/fabric/collection", tags=["资料库"])


@router.get("/inventory", dependencies=[Depends(require_read)])
def collection_inventory():
    """每个入口一行（条数、站上总数、差、状态、最早最晚日期、最近成功时间、一条记录的键路径）加每个入口最新至多 20 条样例。
    数字是 ops/inventory.py snapshot 最近一次写的；还没写过是空表。"""
    from fetch.inventory import read

    return _call(read)


@router.get("/inventory/live", dependencies=[Depends(require_read)])
def collection_inventory_live():
    """跟着采集走的轻数：每个入口"快照以后新入库几条"、每个来源最近一次采到的时间、最新 20 条；每项带它是几点读的。
    同一份结果缓存 60 秒，每条查询走索引、2 秒超时（fetch/inventory_live.py）。"""
    from fetch.inventory_live import live

    return _call(live)


@router.get("/inventory/rows", dependencies=[Depends(require_read)])
def collection_inventory_rows(plans: Annotated[list[str], Query(min_length=1)], paths: Annotated[list[str], Query()] = (), cursor: str | None = None):
    """小窗看表：这几个计划（一个栏目）的记录，最新入库的在前，一页 50 行，游标往后翻；每行是 paths 里那些键路径的值（太长的截断）。只读。"""
    from fetch.inventory_rows import cached_page

    return _call(cached_page, list(plans), list(paths), cursor)


@router.get("/inventory/value", dependencies=[Depends(require_read)])
def collection_inventory_value(version: str, path: str):
    """小窗里点开一个被截断的单元格：这一条版本里这个键路径的全文。只读。"""
    from fetch.inventory_rows import value

    return _call(value, version, path)


@router.get("/ledger", dependencies=[Depends(require_read)])
def collection_ledger():
    """采集资产总账（ops/ledger.py 每天写的那份）：家底页顶部状态卡片读的五列摘要（card）和红灯。只读一个文件，不碰库。
    还没生成过：{"ok": false}。"""
    import json
    import os
    from pathlib import Path

    path = Path(os.environ.get("DATAFABRIC_LEDGER_JSON") or Path.home() / ".local/share/datafabric-ledger/ledger-latest.json")
    try:
        led = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False}
    return {"ok": True, "generated_at": led.get("generated_at"), "card": led.get("card"), "red": led.get("red", [])}
