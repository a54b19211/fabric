"""上市药企名单 → 采集器的清单文件（M46）。名单文件是 Atlas 的 ontology/listed_pharma.json（人写），这里只读它、生成清单：

  python ops/sync_listed.py [--source URL | --from-file PATH] [--out PATH] [--extra-out PATH] [--dry-run] [--allow-drop]

  --source     默认 http://127.0.0.1:8100/api/objects/listed-pharma（Atlas 只读接口，本机，不是外站）
  --from-file  直接读 Atlas 名单文件（自测用；接口返回的行是文件的行再加算出来的栏，结果相同）
  --out        正式清单，默认 fetch/sites/listed_companies.json。回填没到底之前不要放进正在采集的那份仓库（见下）
  --extra-out  临时名单：只含"原来在采的名单里没有"的公司（港股要有 stock_id 才算），格式和正式清单一样，版本号后加 +extra
  --dry-run    只打印汇总，不写文件
  --allow-drop 允许新清单比原来在采的 183 家、35 个代码少（只有名单里标了 active=false 的才该少，那种不用这个开关）

不发任何外站请求：港交所 stock_id 补不到的公司进 pending_stock_id（不进 hkex 段，不会被读），由人查了以后贴回 Atlas 名单文件；
这里只打印"建议写回的补丁"（原有的 183 家或上一版里已有 stock_id、Atlas 文件里还空着的）。Atlas 文件始终人写，这里不改它。
不提交：提交由人做。生成的文件不放生成时间，同样的名单生成同样的文件。

临时名单怎么用（回填没到底之前，补采新公司，不动正式清单、不碰正在跑的回填）：
  1. python ops/sync_listed.py --from-file <Atlas 名单> --out <新正式清单，放在仓库外> --extra-out /data/tmp/listed_companies.extra.json
  2. 港股：DATAFABRIC_LISTED_COMPANIES=/data/tmp/listed_companies.extra.json FABRIC_DB=fabric scripts/fabric.sh run ops/backfill_source.py hkex --deadline 119
     （hkex_reports、sec_8k、sec_filings 同理，各换来源名）
     backfill_source 不用计划状态（fabric_source_watches）、不看名单版本，任务键含 --deadline：用一个以前没用过的值（119），
     就不会和正在跑的回填（ops/recollect.py hkex --backfill，状态按计划存）互相取回、互相覆盖；两边读的是各自进程的名单，互不影响。
  3. 港交所回填读到底、产品点头以后：把新正式清单放进 fetch/sites/listed_companies.json 并提交；临时名单作废。
     那一次换名单会让回填的"续读"报 list_changed_during_backfill——回填已到底，不再续读，所以不碍事；新清单里的公司已在步骤 2 采过，
     同一份公告同一版本不重复存。
"""

import argparse
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_SOURCE = "http://127.0.0.1:8100/api/objects/listed-pharma"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "fetch" / "sites" / "listed_companies.json"
CATEGORY_NOTE = "按名称初分，未核"  # 类别还没人核过的条目带这句；核过的没有这个键
CATEGORIES = ("药企", "研发外包", "器械", "医疗服务", "健康服务", "医药流通", "其他", "重复柜台")


class SyncError(Exception):
    pass


def builtin_lists() -> tuple[list[dict], list[str]]:
    """原来写死在代码里的名单：港交所 183 家、SEC 35 个代码（采集器没有清单文件时用的）。"""
    from fetch.sites.hkex_pharma_list_auto import PHARMA_COMPANIES
    from fetch.sites.sec_filings import TICKERS

    return [dict(c) for c in PHARMA_COMPANIES], list(TICKERS)


def load_atlas(source: str | None, from_file: str | None) -> dict:
    if from_file:
        return json.loads(Path(from_file).read_text(encoding="utf-8"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 本机接口，不走代理
    with opener.open(source or DEFAULT_SOURCE, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def category_of(row: dict | None, builtin: dict, key: str) -> str | None:
    if row and row.get("category"):
        return row["category"]
    return builtin.get(key)


def note_of(row: dict | None, unreviewed: set, code: str) -> str | None:
    """这家的类别核过没有：名单行自己写了类别的看行上有没有标注；用 builtin_categories 的看它在不在未核名单里。"""
    if row and row.get("category"):
        return row.get("category_note")
    return CATEGORY_NOTE if code in unreviewed else None


def rmb_counter_of(code: str, codes: set[str]) -> str | None:
    """人民币柜台（8xxxx）而且港元柜台也在清单里：返回港元柜台代码（读取端同一条规则，fetch/extractors/hkex_fetcher）。"""
    if code.startswith("8") and code.isdigit() and str(int(code) - 80000).zfill(5) in codes:
        return str(int(code) - 80000).zfill(5)
    return None


def hk_entries(atlas_hk: dict, builtin_hk: list[dict], inactive: set, hk_cat: dict, hk_unrev: set, prev_hk: dict, report: dict) -> dict[str, dict]:
    """港股：先放原 183 家（原有的 name、stock_id 优先），再并名单里的港股行；每家带类别。"""
    hk: dict[str, dict] = {}
    for c in builtin_hk:
        if ("HKEX", c["code"]) not in inactive:
            hk[c["code"]] = {"code": c["code"], "name": c["name"], "stock_id": c.get("stock_id"), "from": "builtin"}
    for code, row in sorted(atlas_hk.items()):
        given = row.get("hkex_stock_id")
        if code in hk:
            known = hk[code]["stock_id"]
            if given and known and given != known:
                report["conflicts"].append({"code": code, "builtin_or_previous": known, "atlas": given})
            hk[code].update(name_cn=row["name_cn"], name_en=row["name_en"])
        else:
            hk[code] = {"code": code, "name": row["name_cn"], "stock_id": given or prev_hk.get(code), "from": "atlas",
                        "name_cn": row["name_cn"], "name_en": row["name_en"]}
        if not given and hk[code]["stock_id"]:
            report["patch_for_atlas"].append({"code": code, "hkex_stock_id": hk[code]["stock_id"]})
    for code, entry in hk.items():
        entry["stock_id"] = entry["stock_id"] or prev_hk.get(code)
        entry["category"] = category_of(atlas_hk.get(code), hk_cat, code)
        if note_of(atlas_hk.get(code), hk_unrev, code):
            entry["category_note"] = CATEGORY_NOTE
        dup = rmb_counter_of(code, set(hk))
        if dup:
            entry["rmb_counter_of"] = dup
    return hk


def us_entries(atlas_us: dict, builtin_us: list[str], inactive: set, us_cat: dict, us_unrev: set) -> dict[str, dict]:
    us: dict[str, dict] = {t: {"ticker": t, "cik": None, "from": "builtin"} for t in builtin_us
                           if ("NASDAQ", t) not in inactive and ("NYSE", t) not in inactive and ("OTC", t) not in inactive}
    for t, row in sorted(atlas_us.items()):
        entry = us.setdefault(t, {"ticker": t, "cik": None, "from": "atlas"})
        entry["cik"] = entry["cik"] or row.get("cik")
        entry["name_cn"], entry["name_en"], entry["exchange"] = row["name_cn"], row["name_en"], row["exchange"]
    for t, entry in us.items():
        entry["category"] = category_of(atlas_us.get(t), us_cat, t)
        if note_of(atlas_us.get(t), us_unrev, t):
            entry["category_note"] = CATEGORY_NOTE
    return us


def check_entries(entries: list[dict]) -> None:
    missing = [e.get("code") or e.get("ticker") for e in entries if e["category"] is None]
    if missing:
        raise SyncError("这些代码没有类别（名单行没写 category，builtin_categories 里也没有）：" + "、".join(missing))
    bad = sorted({e["category"] for e in entries} - set(CATEGORIES))
    if bad:
        raise SyncError("不认识的类别：" + "、".join(bad))


def check_not_shrunk(hkex: list[dict], us: dict, builtin_hk: list[dict], builtin_us: list[str], previous: dict | None,
                     inactive: set, allow_drop: bool) -> None:
    """防缩水：原来在采的、上一版清单里有的，新清单里都要还在（名单里标了 active=false 的除外）。"""
    was_hk = {c["code"] for c in builtin_hk} | {c["code"] for c in (previous or {}).get("hkex", [])}
    was_us = set(builtin_us) | {c["ticker"] for c in (previous or {}).get("sec", [])}
    lost_hk = sorted(c for c in was_hk - {e["code"] for e in hkex} if ("HKEX", c) not in inactive)
    lost_us = sorted(t for t in was_us - set(us) if ("NASDAQ", t) not in inactive and ("NYSE", t) not in inactive and ("OTC", t) not in inactive)
    if (lost_hk or lost_us) and not allow_drop:
        raise SyncError("新清单比原来在采的少了：港股 " + "、".join(lost_hk) + "；美股 " + "、".join(lost_us)
                        + "（要少就在名单里标 active=false，或加 --allow-drop）")


def keys_of(data: dict | None) -> set[str]:
    data = data or {}
    return {f"hkex:{c['code']}" for c in data.get("hkex", [])} | {f"sec:{c['ticker']}" for c in data.get("sec", [])}


def cninfo_entries(active: list[dict]) -> list[dict]:
    rows = [r for r in sorted(active, key=lambda r: r["code"]) if r["exchange"] in ("SSE", "SZSE")]
    return [{"code": r["code"], "name_cn": r["name_cn"], "exchange": r["exchange"], "cninfo_org_id": r.get("cninfo_org_id"),
             "category": r["category"], **({"category_note": CATEGORY_NOTE} if r.get("category_note") else {})} for r in rows]


def news_entries(active: list[dict]) -> list[dict]:
    """每家公司的新闻栏目（M64）：名单行上的 news_page 原样带过来，加上公司名和代码；没写的公司不出现。"""
    return [{"company": next((a for a in r.get("aliases") or [] if any("一" <= ch <= "鿿" for ch in a)), r["name_cn"]), "name_cn": r["name_cn"], "exchange": r["exchange"], "code": r["code"],
             **r["news_page"]} for r in sorted(active, key=lambda r: (r["exchange"], r["code"])) if r.get("news_page")]


def summary_of(formal: dict, extra: dict, previous: dict | None, rows: list[dict]) -> dict:
    before, now = keys_of(previous), keys_of(formal)
    every = formal["hkex"] + formal["sec"] + formal["cninfo"]
    return {"version": formal["version"], "hkex": len(formal["hkex"]), "sec": len(formal["sec"]), "cninfo": len(formal["cninfo"]),
            "news": len(formal["news"]), "pending": len(formal["pending_stock_id"]), "pending_stock_id": formal["pending_stock_id"],
            "extra_hkex": len(extra["hkex"]), "extra_sec": len(extra["sec"]),
            "added": sorted(now - before) if previous else None, "removed": sorted(before - now) if previous else None,
            "by_category": {cat: sum(e["category"] == cat for e in every) for cat in CATEGORIES},
            "category_unreviewed": sum(bool(e.get("category_note")) for e in every),
            "skipped_bse": sum(r["exchange"] == "BSE" for r in rows), "requests": 0}


def pending_of(hk: dict[str, dict]) -> list[dict]:
    return [{"code": c, "name_cn": e.get("name_cn") or e["name"]} for c, e in sorted(hk.items()) if not e["stock_id"]]


def extra_of(formal: dict) -> dict:
    """临时名单：只含原来没在采的公司（港股要有 stock_id；没有的在 pending_stock_id 里等人查）。"""
    new = lambda rows: [e for e in rows if e["from"] != "builtin"]  # noqa: E731
    return {"version": formal["version"] + "+extra", "source": "atlas /api/objects/listed-pharma（临时名单：只含原来没在采的公司）",
            "hkex": new(formal["hkex"]), "sec": new(formal["sec"])}


def build(atlas: dict, builtin_hk: list[dict], builtin_us: list[str], previous: dict | None, allow_drop: bool = False) -> tuple[dict, dict, dict]:
    """(正式清单, 临时名单, 报告)。纯函数：不读文件、不出网。"""
    rows = atlas.get("orgs", [])
    cats = atlas.get("builtin_categories") or {}
    inactive = {(r["exchange"], r["code"]) for r in rows if r.get("active") is False}
    active = [r for r in rows if r.get("active", True)]
    prev_hk = {c["code"]: c.get("stock_id") for c in (previous or {}).get("hkex", [])}
    unrev = lambda m: set((atlas.get("builtin_category_unreviewed") or {}).get(m, []))  # noqa: E731
    by_code = lambda ex: {r["code"]: r for r in active if r["exchange"] in ex}  # noqa: E731
    report: dict = {"conflicts": [], "patch_for_atlas": []}
    hk = hk_entries(by_code(("HKEX",)), builtin_hk, inactive, cats.get("HKEX", {}), unrev("HKEX"), prev_hk, report)
    us = us_entries(by_code(("NASDAQ", "NYSE", "OTC")), builtin_us, inactive, cats.get("US", {}), unrev("US"))
    hkex, sec = [hk[c] for c in sorted(hk) if hk[c]["stock_id"]], [us[t] for t in sorted(us)]
    cninfo = cninfo_entries(active)
    check_entries(list(hk.values()) + sec + cninfo)
    check_not_shrunk(hkex, us, builtin_hk, builtin_us, previous, inactive, allow_drop)

    formal = {"version": atlas["version"], "source": "atlas /api/objects/listed-pharma", "hkex": hkex, "sec": sec, "cninfo": cninfo,
              "news": news_entries(active), "pending_stock_id": pending_of(hk)}
    extra = extra_of(formal)
    report.update(summary_of(formal, extra, previous, rows))
    return formal, extra, report


def dump(data: dict) -> str:
    """固定缩进、键顺序按构造顺序；同样的输入同样的字节。"""
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source")
    parser.add_argument("--from-file")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--extra-out")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-drop", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out)
    previous = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    builtin_hk, builtin_us = builtin_lists()
    try:
        formal, extra, report = build(load_atlas(args.source, args.from_file), builtin_hk, builtin_us, previous, args.allow_drop)
    except SyncError as exc:
        print(json.dumps({"error": "sync_refused", "message": str(exc)}, ensure_ascii=False))
        return 2
    changed = {}
    if not args.dry_run:
        changed["out"] = write_if_changed(out, dump(formal))
        if args.extra_out:
            changed["extra_out"] = write_if_changed(Path(args.extra_out), dump(extra))
    print(json.dumps({**report, "written": changed or "dry_run"}, ensure_ascii=False))
    if report["pending"]:
        print("港股还没有 stock_id 的公司不会被采集：查到披露易编号后，把 hkex_stock_id 贴回 Atlas 名单文件（pending_stock_id 里列了代码）", file=sys.stderr)
    if report["extra_hkex"] or report["extra_sec"]:
        print("有新公司：回填没到底之前不要换正式清单，用 --extra-out 的临时名单补采（用法见本文件开头）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
