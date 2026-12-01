"""按季度取 AACT 每月第一份 flat 快照：一次一份，下完抽出雷达要的几项存小文件，删原包。M65。
用法（走 scripts/fabric.sh run）：ops/aact_quarterly.py <输出目录> <YYYY-MM> [<YYYY-MM> ...]
已存在的月份跳过。来源：AACT（CTTI）。
"""
import os
import subprocess
import sys

from fetch import aact_archive as a


def main(out: str, months: list) -> int:
    for m in months:
        tsv = os.path.join(out, "aact-" + m + ".tsv")
        if os.path.exists(tsv):
            print(m, "skip", flush=True)
            continue
        # 每月第一份：同月清单里最早的一份
        cands = [s for s in a.list_monthly("flat", m + "-01", m + "-28")]
        s = min(cands, key=lambda x: x["created_at"])
        z = os.path.join(out, "flat-" + m + ".zip")
        a.download("flat", s["id"], z, s["size_bytes"])
        here = os.path.dirname(os.path.abspath(__file__))
        r = subprocess.run([sys.executable, "-I", os.path.join(here, "aact_extract.py"), z, m, tsv + ".tmp"], capture_output=True, text=True)
        if r.returncode != 0:
            print(m, "extract failed", flush=True)
            return 1
        os.replace(tsv + ".tmp", tsv)
        os.remove(z)
        print(m, s["id"], s["created_at"], s["size_bytes"], r.stdout.strip(), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
