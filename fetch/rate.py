"""按站点限速：同一限速组（来源目录里的 rate_group，主机名后缀）的两个请求之间至少隔 min_interval_seconds 秒。

这台机器上的所有采集进程（几个 RQ worker、命令行）共用同一份“下一次可以发的时间”：每个限速组一个文件，放在
DATAFABRIC_RATE_DIR 下，读写时加文件锁（fcntl.flock），排着队取号。几个进程一起抓同一个站，加起来也不超过这个速率。
目录里没有的主机按自己的主机名成组，间隔 1 秒。

openFDA（api.fda.gov）另有按天的请求数上限（M37-R3）：没有密钥时官方上限是每个 IP 每天 1,000 次，这里封在 900 次；环境变量
DATAFABRIC_OPENFDA_KEY 配了，请求带上密钥（api_key 参数），上限改 100,000。计数放在同一个 DATAFABRIC_RATE_DIR 下
（api.fda.gov.daily：日期和当天已发的请求数，加文件锁），这台机器上的所有进程共用；天按 UTC 日期算，换天重新数。
"""

from __future__ import annotations

import fcntl
import os
import random
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_INTERVAL = 1.0  # 目录里没有的主机

OPENFDA_HOST = "api.fda.gov"
OPENFDA_KEY = "DATAFABRIC_OPENFDA_KEY"  # 环境变量：openFDA 的密钥。只在发请求时读，不进仓库、不打印、不写进续读位置和回执
OPENFDA_DAILY = 900  # 没有密钥：官方上限 1,000 次/天/IP，留 100 次余量
OPENFDA_DAILY_KEYED = 100_000  # 配了密钥


def _gate_dir() -> Path:
    path = Path(os.environ.get("DATAFABRIC_RATE_DIR", "/tmp/datafabric-rate"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def wait(group: str, interval: float, spread: float = 0.0) -> None:
    """阻塞到本组可以发下一个请求：取号（下一次可发时间往后推 interval），再睡到号上的时间。
    spread 大于 0：每次的间隔是 interval 到 interval + spread 秒之间的随机数，不按固定节拍（登记平台 M56：8 到 15 秒）。"""
    if interval <= 0:
        return
    if spread > 0:
        interval += random.uniform(0, spread)
    path = _gate_dir() / (re.sub(r"[^A-Za-z0-9._-]", "_", group) + ".gate")
    with open(path, "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)  # 关文件时自动解锁
        stream.seek(0)
        try:
            next_at = float(stream.read().strip() or 0)
        except ValueError:
            next_at = 0.0
        now = time.time()
        start = max(now, next_at)
        stream.seek(0)
        stream.truncate()
        stream.write(repr(start + interval))
    if start > now:
        time.sleep(start - now)


def group_for_url(url: str):
    """URL 所属的来源声明（来源目录里的 rate_group 是主机名后缀，最长的后缀优先）。不认识的主机返回 None。"""
    from fetch.catalog import SPECS

    host = (urlparse(url).hostname or "").lower()
    best = None
    for spec in SPECS:
        group = spec.rate_group.lower()
        if host == group or host.endswith("." + group):
            if best is None or len(group) > len(best.rate_group) or (
                    len(group) == len(best.rate_group) and spec.min_interval_seconds > best.min_interval_seconds):
                best = spec  # 最长的后缀优先；同一个限速组取间隔最长的那个来源（同站一个门，按最严的间隔，如 fda.gov 的 30 秒）
    return best


def wait_for_url(url: str) -> None:
    """按 URL 的主机等限速。"""
    spec = group_for_url(url)
    if spec is not None:
        if spec.interval_spread:
            wait(spec.rate_group, spec.min_interval_seconds, spec.interval_spread)
        else:
            wait(spec.rate_group, spec.min_interval_seconds)
    else:
        wait((urlparse(url).hostname or "unknown").lower(), DEFAULT_INTERVAL)


# ---- openFDA 每天的请求数 -----------------------------------------------------------------------------------


def is_openfda(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() == OPENFDA_HOST


def openfda_key() -> str | None:
    """配了的 openFDA 密钥（没配、全是空白都是 None）。"""
    return (os.environ.get(OPENFDA_KEY) or "").strip() or None


def daily_limit(url: str) -> int | None:
    """这个网址所在主机每天最多发几次请求；没有按天的上限是 None。"""
    if not is_openfda(url):
        return None
    return OPENFDA_DAILY_KEYED if openfda_key() else OPENFDA_DAILY


def _today() -> date:
    return datetime.now(timezone.utc).date()


def next_day_start() -> datetime:
    """下一个 UTC 日的零点：按天的额度这时候重新数。"""
    return datetime.combine(_today() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)


def take_daily(url: str) -> bool:
    """真要发一个请求之前取一个按天的号：没有按天上限的主机总是 True；今天已发的数没到上限就加 1 返回 True，到了返回 False
    （不加）。重发也各取一个号。"""
    limit = daily_limit(url)
    if limit is None:
        return True
    today = _today().isoformat()
    with open(_gate_dir() / (OPENFDA_HOST + ".daily"), "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)  # 关文件时自动解锁
        stream.seek(0)
        day, _, used = stream.read().strip().partition(" ")
        used = int(used) if day == today and used.isdigit() else 0  # 换天了（或文件坏了）：重新数
        if used >= limit:
            return False
        stream.seek(0)
        stream.truncate()
        stream.write(f"{today} {used + 1}")
    return True
