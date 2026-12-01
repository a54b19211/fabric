"""从 AACT flat 归档里只取雷达盯的几项：登记号、状态、主要完成日期、入组人数、分期、牵头申办方，加归档月份。M65。

用法：python ops/aact_extract.py <归档zip> <归档月份YYYY-MM> <输出tsv>
只读 studies.txt、sponsors.txt 两张表，不把整库解出来。来源：AACT（CTTI），数据源自 ClinicalTrials.gov。
若 /data/reference/aact/watch.txt 存在（回放评测要看的登记号，一行一个），把这几个试验在 studies 里的整行
另存成同目录的 aact-watch-<月份>.json（数量只有几个，用来做回放评测的前后两版）。
"""

import csv
import io
import json
import os
import sys
import zipfile

csv.field_size_limit(1 << 30)
WATCH = "/data/reference/aact/watch.txt"


def _rows(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", newline=""), delimiter="|", quoting=csv.QUOTE_NONE)


def main(zip_path: str, month: str, out: str) -> int:
    watch = set(open(WATCH, encoding="utf-8").read().split()) if os.path.exists(WATCH) else set()
    kept = {}
    with zipfile.ZipFile(zip_path) as zf:
        lead = {}
        for r in _rows(zf, "sponsors.txt"):
            if r.get("lead_or_collaborator") == "lead":
                lead[r["nct_id"]] = r.get("name", "")
        n = 0
        with open(out, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t", lineterminator="\n")
            w.writerow(["nct_id", "snapshot_month", "overall_status", "primary_completion_date", "enrollment", "phase", "lead_sponsor"])
            for r in _rows(zf, "studies.txt"):
                w.writerow([r["nct_id"], month, r.get("overall_status", ""), r.get("primary_completion_date", ""), r.get("enrollment", ""), r.get("phase", ""), lead.get(r["nct_id"], "")])
                n += 1
                if r["nct_id"] in watch:
                    kept[r["nct_id"]] = dict(r, lead_sponsor=lead.get(r["nct_id"], ""))
    if watch:
        with open(os.path.join(os.path.dirname(out), "aact-watch-" + month + ".json"), "w", encoding="utf-8") as g:
            json.dump({"month": month, "studies": kept}, g, ensure_ascii=False, indent=1)
    print(n)
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:4]))
