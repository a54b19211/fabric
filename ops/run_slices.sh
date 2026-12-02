#!/bin/bash
# ICTRP 分段重导：最多跑 6 轮，每轮跳过已完整/已拆/确认为空的段，世卫回错误页的段下一轮再试；两轮之间隔 1 小时。
cd /data/tmp/ictrp-pm
for pass in 1 2 3 4 5 6; do
  echo "$(date -u +%FT%TZ) pass $pass"
  python3 ictrp_slices.py /data/reference/ictrp/slices-20261202 $(cat seeds.txt)
  python3 - <<"PY" && break
import json
last = {}
for l in open("/data/reference/ictrp/slices-20261202/00-slices.jsonl", encoding="utf-8"):
    r = json.loads(l); last[r["prefix"]] = r["state"]
raise SystemExit(1 if "who_error" in last.values() else 0)
PY
  sleep 3600
done
echo RUN-DONE
