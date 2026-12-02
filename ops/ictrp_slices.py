"""ICTRP re-export in slices until each file is complete (owner agreed the terms on 12-02 in the PM session: free, academic
non-commercial, cite source and date, no commercial use). One reader; ictrp_export.py keeps 5 s between requests.
WHO's result page gives no total count, and the same search exported twice can come back cut at different places
(ITMCTR: 10,687 then 8,880 trials). So a slice is complete only when it holds at most MAX_PER_FILE trials, its file ends
after a closed <Trial>, and a second export returns the same set of trial IDs. Otherwise it is split into ten narrower
prefixes, down to MAX_LEN characters (1,000-number serial ranges); a leaf that still differs is recorded as incomplete.
Seed prefixes follow the ID shape (ChiCTR + 2-digit year + 00 + serial; ITMCTR + 4-digit year + serial), so no export is
spent on a level where every trial shares the digit.
Usage: python3 ictrp_slices.py <out_dir> <prefix> [<prefix> ...]   e.g. ITMCTR2026 ChiCTR25000 ChiCTR25001"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
LEDGER = OUT / "00-slices.jsonl"
MAX_LEN = 13
MAX_PER_FILE = 3000
ID = re.compile(rb"<TrialID>\s*([^<\s]+)\s*</TrialID>")
done = {}
if LEDGER.exists():
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        done[r["prefix"]] = r


def log(rec):
    rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(json.dumps(rec, ensure_ascii=False), flush=True)


def export(prefix, out):
    """One export of prefix* to out. Returns (kind, ids, detail): kind is file / empty / error."""
    for stale in (out, Path(str(out) + ".err.html")):
        stale.unlink(missing_ok=True)
    p = subprocess.run([sys.executable, str(HERE / "ictrp_export.py"), prefix + "*", str(out)], capture_output=True, text=True, timeout=3600, cwd=HERE)
    text = p.stdout + p.stderr
    last = text.strip().splitlines()[-1][:200] if text.strip() else ""
    if "captcha" in text.lower() or "refusal" in text.lower():
        log({"prefix": prefix, "state": "stopped_by_site", "detail": last})
        sys.exit("site refused; stopping")
    if not out.exists():
        return ("empty" if "no export button" in text else "error"), None, last
    raw = out.read_bytes()
    ids = ID.findall(raw)
    tail = raw[raw.rfind(b"</Trial>") + len(b"</Trial>"):] if ids else raw
    if ids and re.fullmatch(rb"\s*(</Trials[^>]*>\s*)?", tail) is None:
        return "cut", set(ids), last  # stopped in the middle of a trial
    return ("file" if ids else "empty"), set(ids), last


def split(prefix, rec):
    log({**rec, "prefix": prefix, "state": "split"})
    (OUT / f"{prefix}.xml").unlink(missing_ok=True)
    for d in "0123456789":
        run(prefix + d)
        time.sleep(10)


def run(prefix):
    if prefix in done:
        st = done[prefix]["state"]
        if st == "split":
            for d in "0123456789":
                run(prefix + d)
        if st in ("complete", "empty", "split", "incomplete_leaf"):
            return  # a who_error is tried again on the next run
    out = OUT / f"{prefix}.xml"
    kind, ids, detail = export(prefix, out)
    for wait in (600, 1800):  # WHO's error page is about WHO, not the slice size: wait and ask again, never split on it
        if kind != "error":
            break
        time.sleep(wait)
        kind, ids, detail = export(prefix, out)
    if kind == "error":
        log({"prefix": prefix, "state": "who_error", "detail": detail})
        return
    if kind == "empty":
        log({"prefix": prefix, "state": "empty"})
        return
    n = len(ids) if ids else 0
    small = kind == "file" and n <= MAX_PER_FILE
    if small:
        check = OUT / f"{prefix}.check.xml"
        kind2, ids2, _ = export(prefix, check)
        check.unlink(missing_ok=True)
        if kind2 == "error":  # the check itself hit WHO's error page: try this slice again on the next run
            log({"prefix": prefix, "state": "who_error", "detail": "second export got WHO error page", "trials": n})
            return
        if kind2 == "file" and ids2 == ids:
            log({"prefix": prefix, "state": "complete", "trials": n, "check": "two_exports_same_ids"})
            return
        rec = {"trials": n, "second": len(ids2) if ids2 else 0, "kind": kind, "kind2": kind2}
    else:
        rec = {"trials": n, "kind": kind, "detail": detail}
    if len(prefix) >= MAX_LEN:
        log({**rec, "prefix": prefix, "state": "incomplete_leaf"})
        return
    split(prefix, rec)


for pre in sys.argv[2:]:
    run(pre)
print("ALL-DONE", flush=True)
