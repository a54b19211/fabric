#!/bin/sh
# 采集资产总账的每日一跑（datafabric-ledger.service 调，也可以手动跑）。两步都只读：
#   1. 用 atlas 的包装命令导出对象册引用过的原件版本（ops/ledger_atlas/ledger_atlas_versions.py）；失败不拦第二步，总账里亮红灯。
#   2. 用 fabric 的包装命令写总账（ops/ledger.py；参数原样传过去，比如 --out-dir）。
# 不打印任何环境变量和连接串。
set -u
FABRIC=$(cd "$(dirname "$0")/.." && pwd)
ATLAS=${ATLAS_ROOT:-/data/projects/atlas}
STATE="$HOME/.local/share/datafabric-ledger"
mkdir -p "$STATE"
PYTHONPATH="$FABRIC/ops/ledger_atlas" "$ATLAS/scripts/atlas.sh" run ledger_atlas_versions "$STATE/atlas-versions.txt" \
    || echo "ledger_daily: atlas step failed" >&2
cd "$FABRIC" && exec env FABRIC_DB=fabric "$FABRIC/scripts/fabric.sh" run ops/ledger.py --atlas-versions "$STATE/atlas-versions.txt" "$@"
