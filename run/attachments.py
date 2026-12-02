"""加工层附件解析的运行入口（V023）。解析在事务外进行，可与发布器并行；重复运行不重复处理。

用法：
  python -m run.attachments --once [--batch 20]
  python -m run.attachments --loop --poll-seconds 60
  python -m run.attachments --once --batch 500 --source nmpa --source cde   # 只做这几个来源的附件

存量清零的通道（12-02，见 clean.derived_text.LANES）：
  python -m run.attachments --once --lane text --shard 0/6 --batch 100000 --time-budget 86400   # 只用本机读法，要 OCR 的跳过
  python -m run.attachments --once --lane text --sample 50 --seed 1                              # 先随机小批
  python -m run.attachments --once --lane ocr --batch 100000 --time-budget 259200                # 自部署 MinerU，单路
  python -m run.attachments --once --lane ocr --version <版本号> ...                              # 只做这几份（不看已有结果）
  python -m run.attachments --backlog                                                            # 只读：待解析存量分口径计数
"""

import argparse
import json
import time

from clean.derived_text import LANES, process


def _shard(value):
    k, n = (int(x) for x in value.split("/"))
    if not 0 <= k < n:
        raise argparse.ArgumentTypeError("shard 写成 k/n，0 <= k < n")
    return k, n


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=int, default=20)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=60)
    parser.add_argument("--source", action="append", default=[], help="只做这个来源的附件（可写多次）；不给就是全部")
    parser.add_argument("--lane", choices=LANES, default="cloud")
    parser.add_argument("--shard", type=_shard, default=None, help="k/n：只领第 k 片（几个进程并行）")
    parser.add_argument("--time-budget", type=int, default=1800, help="一批最多用多少秒")
    parser.add_argument("--version", action="append", default=[], help="只做这个版本（可写多次），不看已有结果")
    parser.add_argument("--sample", type=int, default=0, help="从待领的核心附件里按种子随机取 N 个做")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--backlog", action="store_true", help="只读：待解析存量分口径计数")
    args = parser.parse_args()
    if args.backlog:
        from ops.attachment_backlog import main as backlog

        return backlog()
    scope = {"sources": args.source} if args.source else {}
    versions = args.version or None
    if args.sample:
        versions = _sample(args)
        print(json.dumps({"sample": versions}), flush=True)
    while True:
        out = process(batch=args.batch if versions is None else len(versions), lane=args.lane, shard=args.shard,
                      time_budget_seconds=args.time_budget, versions=versions, **scope)
        print(json.dumps(out, ensure_ascii=False), flush=True)
        if not args.loop:
            return
        time.sleep(args.poll_seconds)


def _sample(args):
    from clean.derived_text import ATTACHMENT_SOURCES, core_ids
    from store.records import fabric_engine

    with fabric_engine().connect() as conn:
        return core_ids(conn, args.source or ATTACHMENT_SOURCES, args.lane, sample=args.sample, seed=args.seed)


if __name__ == "__main__":
    main()
