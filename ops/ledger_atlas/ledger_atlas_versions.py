"""采集资产总账（ops/ledger.py）的对象册一侧：对象册的说法引用过哪些资料库版本（atlas_claims.version_id 去重），一行一个写进文件。
只读（只读事务，60 秒封顶）。用 atlas 的包装命令跑，不在 fabric 环境里连 atlas 库：
    PYTHONPATH=<fabric>/ops/ledger_atlas <atlas>/scripts/atlas.sh run ledger_atlas_versions <输出文件>
连库出错只打印异常类名（不打印原文，原文可能带连接串）。"""

import os
import sys


def main(out: str) -> int:
    try:
        from db.session import get_engine
        from sqlalchemy import text

        tmp = out + ".part"
        n = 0
        with get_engine().connect() as conn, open(tmp, "w", encoding="utf-8") as fh:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL statement_timeout = '60s'"))
            for (version_id,) in conn.execute(text("SELECT DISTINCT version_id FROM atlas_claims WHERE version_id IS NOT NULL")):
                fh.write(str(version_id).strip() + "\n")
                n += 1
        os.replace(tmp, out)
    except Exception as exc:  # noqa: BLE001 -- 只报类名
        print(f"ledger_atlas_versions: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"ledger_atlas_versions: {n} versions")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: ledger_atlas_versions <out-file>", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
