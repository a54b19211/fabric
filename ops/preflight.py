"""采集前自检：每个定时计划按当前进程的环境变量走直连还是走代理，和期望对不对得上。不连库，不出网。

干什么：fetch/catalog.py 的每个定时计划（WATCHES）取它来源的限速组（rate_group，主机名后缀）当主机，用 fetch/transport.py
  的 _env_proxy（读 HTTP_PROXY / HTTPS_PROXY，除去 NO_PROXY 里的主机，和采集时的判断是同一个）看它直连还是走代理，
  再对期望表。2026-11-25 的重采带着终端的全局代理，药监局、CDE 被境外出口访问，药监局回 412（15 号摸底 2.3）：
  国内站点走了代理，这里就报不符。
期望：.gov.cn、.org.cn、.com.cn 结尾或 phirda.com 的主机必须直连（direct）；其余必须走代理（proxy）；
  限速组不是主机名的（如 rss_press）记 n/a，算通过。
怎么跑（仓库根目录；经 scripts/fabric.sh 用的是服务的那份环境）：
  scripts/fabric.sh run ops/preflight.py
每个计划一行 {"watch_id","host","route","expect","ok"}，最后一行 {"watches": n, "bad": k, "ok": true|false}；有不符退出码 1。
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fetch.catalog import WATCHES, spec  # noqa: E402
from fetch.transport import _env_proxy  # noqa: E402

# 期望（改这里就改期望）：这些后缀的主机必须直连，其余必须走代理
DIRECT_SUFFIXES = (".gov.cn", ".org.cn", ".com.cn")
DIRECT_HOSTS = ("phirda.com",)
NOT_A_HOST = "n/a"


def is_host(group: str) -> bool:
    """限速组像不像主机名：带点。rss_press 这样的组名不是主机，没有可判的路由。"""
    return "." in group


def expected_route(host: str) -> str:
    if not is_host(host):
        return NOT_A_HOST
    direct = host.endswith(DIRECT_SUFFIXES) or any(host == name or host.endswith("." + name) for name in DIRECT_HOSTS)
    return "direct" if direct else "proxy"


def actual_route(host: str) -> str:
    if not is_host(host):
        return NOT_A_HOST
    return "proxy" if _env_proxy(f"https://{host}/") else "direct"


def check_watches() -> list[dict]:
    """每个定时计划一行；按调用时的进程环境变量判断。"""
    rows = []
    for watch in WATCHES:
        host = spec(watch["request"]["source_id"]).rate_group.lower()
        route, expect = actual_route(host), expected_route(host)
        rows.append({"watch_id": watch["id"], "host": host, "route": route, "expect": expect, "ok": route == expect})
    return rows


def main() -> int:
    rows = check_watches()
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    bad = sum(not row["ok"] for row in rows)
    print(json.dumps({"watches": len(rows), "bad": bad, "ok": bad == 0}, ensure_ascii=False))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
