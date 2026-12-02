#!/bin/sh
# 巨潮按名单补采，每晚一次（datafabric-cninfo-bylist.timer，北京 22:10 起；ops/cninfo_by_list.py 自己只在 22–07 点读、07:00 前停）。
# 名单文件：环境变量 CNINFO_BY_LIST_FILE（单元文件里给，默认 /data/reference/cninfo-lists/key30.txt）。名单不在或是空的：
# 打一行"等名单"退出 0，不连库、不发请求。日志：CNINFO_BY_LIST_LOG_DIR（默认 /data/tmp/cninfo-by-list）下 run-<北京日期>.log，
# 总账（ops/ledger.py）按这个位置看今晚跑没跑。退出码同 ops/cninfo_by_list.py（3 = 时段外或有别的巨潮读者，单元文件里算正常）。
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
LIST=${CNINFO_BY_LIST_FILE:-/data/reference/cninfo-lists/key30.txt}
LOG_DIR=${CNINFO_BY_LIST_LOG_DIR:-/data/tmp/cninfo-by-list}
if [ ! -s "$LIST" ]; then
    echo "等名单：$LIST 还没有（名单放到这里以后，每晚北京 22:10 自动按名单补采）"
    exit 0
fi
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/run-$(TZ=Asia/Shanghai date +%Y%m%d).log"
echo "名单补采：$LIST，日志 $LOG"
cd "$ROOT" || exit 1
FABRIC_DB=fabric exec "$ROOT/scripts/fabric.sh" run ops/cninfo_by_list.py "$LIST" >> "$LOG" 2>&1
