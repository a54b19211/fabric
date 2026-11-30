"""家底页读的每日快照（M55-R2）：GET /api/fabric/collection/inventory，读令牌。只读两张小表，不碰版本大表。"""

from fastapi import APIRouter, Depends

from api.routers.fabric import _call, require_read

router = APIRouter(prefix="/api/fabric/collection", tags=["资料库"])


@router.get("/inventory", dependencies=[Depends(require_read)])
def collection_inventory():
    """每个入口一行（条数、站上总数、差、状态、最早最晚日期、最近成功时间、一条记录的键路径）加每个入口最新至多 20 条样例。
    数字是 ops/inventory.py snapshot 最近一次写的；还没写过是空表。"""
    from fetch.inventory import read

    return _call(read)
