"""AACT（CTTI 整理的 ClinicalTrials.gov 整库）的按月归档读取：列清单、列每月第一份、流式下载。M65 探路用。

用法（走包装命令，它加载环境）：
  FABRIC_DB=fabric scripts/fabric.sh run -m fetch.aact_archive list
  FABRIC_DB=fabric scripts/fabric.sh run -m fetch.aact_archive monthly [flat|postgres] [from] [to]
只用标准库。密钥只从环境变量 AACT_API_KEY 读，不打印、不进日志、不落文件。
来源标注：来自 AACT（CTTI）。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://aact.ctti-clinicaltrials.org/api/v1"
KEY_ENV = "AACT_API_KEY"


def _api_key() -> str:
    # 密钥从环境配置 AACT_API_KEY 读，不写在代码里；12-01 主人在 AACT 网站 Settings > API keys 里建的，失效了去那里重新生成
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise RuntimeError(f"{KEY_ENV} is not set in the environment")
    return key


def auth_headers() -> dict:
    # 密钥从环境配置 AACT_API_KEY 读，不写在代码里；12-01 主人在 AACT 网站 Settings > API keys 里建的，失效了去那里重新生成
    return {"Authorization": "Bearer " + _api_key(), "Accept": "application/json"}


def redact(headers: dict) -> dict:
    """日志里用：认证头打码。"""
    return {k: ("***" if k.lower() in ("authorization", "x-api-key") else v) for k, v in headers.items()}


def get_json(path: str, timeout: int = 60):
    req = urllib.request.Request(BASE + path, headers=auth_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def list_snapshots():
    return get_json("/snapshots")


def list_monthly(kind: str = "flat", start: str = "", end: str = ""):
    """每月第一份快照，新的在前，不分页；start、end 为 YYYY-MM-DD。"""
    q = "&".join(x for x in (f"from={start}" if start else "", f"to={end}" if end else "") if x)
    return get_json(f"/snapshots/{kind}/monthly" + ("?" + q if q else ""))["data"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def download(kind: str, snap_id: int, dest: str, size: int, tries: int = 6) -> None:
    """流式下到 dest；断了续（.part 文件 + Range）。每次重新请求下载接口，不存签名地址；
    跳到签名地址时不带认证头；遇 429 按 Retry-After 等。"""
    part = dest + ".part"
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(tries):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have == size:
            break
        try:
            opener.open(urllib.request.Request(f"{BASE}/snapshots/{kind}/{snap_id}/download", headers=auth_headers()), timeout=60)
            raise RuntimeError("download endpoint did not redirect")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "60")) + 1)
                continue
            if e.code not in (301, 302, 303, 307, 308):
                raise
            url = e.headers["Location"]
        hdr = {"Range": f"bytes={have}-"} if have else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=120) as r, open(part, "ab" if have else "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
        except (OSError, urllib.error.URLError):
            time.sleep(5)
    if os.path.getsize(part) != size:
        raise RuntimeError("download incomplete")
    os.replace(part, dest)


def main(argv) -> int:
    if argv and argv[0] == "monthly":
        json.dump(list_monthly(*(argv[1:2] or ["flat"]), *(argv[2:4])), sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if len(argv) != 1 or argv[0] != "list":
        print("usage: python -m fetch.aact_archive list | monthly [flat|postgres] [from] [to]", file=sys.stderr)
        return 2
    json.dump(list_snapshots(), sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
