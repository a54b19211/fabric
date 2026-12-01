"""AACT（CTTI 整理的 ClinicalTrials.gov 整库）的按月归档读取：只列清单、取单份。M65 探路用。

用法（走包装命令，它加载环境）：
  FABRIC_DB=fabric scripts/fabric.sh run -m fetch.aact_archive list
只用标准库。密钥只从环境变量 AACT_API_KEY 读，不打印、不进日志、不落文件。
"""

import json
import os
import sys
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


def main(argv) -> int:
    if len(argv) != 1 or argv[0] != "list":
        print("usage: python -m fetch.aact_archive list", file=sys.stderr)
        return 2
    data = list_snapshots()
    json.dump(data, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
