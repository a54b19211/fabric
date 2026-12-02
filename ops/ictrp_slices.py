"""ICTRP re-export in slices until each file is complete (owner agreed the terms on 12-02 in the PM session: free, academic
non-commercial, cite source and date, no commercial use). One reader, ictrp_export.py keeps 5 s between requests.
A slice is complete when the number of closed <Trial> elements equals the trial count WHO reports for that search.
Otherwise (cut file, WHO error page) it is split into ten narrower prefixes, down to MIN_WIDTH-wide serial ranges.
Usage: python3 ictrp_slices.py <out_dir> <prefix> [<prefix> ...]   e.g. ChiCTR25 ITMCTR"""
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
MAX_LEN = 13  # "ChiCTR25000" + 2 digits: serial ranges of 1,000 numbers at the narrowest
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


def export(prefix):
    out = OUT / f"{prefix}.xml"
    for stale in (out, Path(str(out) + ".err.html")):
        stale.unlink(missing_ok=True)
    p = subprocess.run([sys.executable, str(HERE / "ictrp_export.py"), prefix + "*", str(out)], capture_output=True, text=True, timeout=3600, cwd=HERE)
    text = p.stdout + p.stderr
    m = re.search(r"count text: ([\d,]+)\s+records?\s+for\s+([\d,]+)\s+trials?", text, re.I)
    m2 = re.search(r"count text: ([\d,]+)\s+(?:records|trials)", text, re.I)
    reported = int(m.group(2).replace(",", "")) if m else (int(m2.group(1).replace(",", "")) if m2 else None)
    count_line = next((l for l in text.splitlines() if l.startswith("count text:")), "")
    if "captcha" in text.lower() or "refusal" in text.lower():
        log({"prefix": prefix, "state": "stopped_by_site", "detail": text.strip().splitlines()[-1][:200]})
        sys.exit("site refused; stopping")
    if not out.exists():
        empty = reported == 0 or (re.search(r"count text: None", text) and "no export button" in text)
        return reported, None, ("empty" if empty else "error"), text.strip().splitlines()[-1][:200] if text.strip() else ""
    raw = out.read_bytes()
    got = raw.count(b"</Trial>")
    tail = raw[raw.rfind(b"</Trial>") + len(b"</Trial>"):] if got else raw
    clean_end = got > 0 and re.fullmatch(rb"\s*(</Trials>\s*)?", tail) is not None  # nothing cut after the last closed trial
    return reported, got, ("file_clean" if clean_end else ("empty" if got == 0 and reported in (None, 0) else "file")), count_line


def run(prefix):
    if prefix in done and done[prefix]["state"] in ("complete", "empty", "split"):
        if done[prefix]["state"] == "split":
            for d in "0123456789":
                run(prefix + d)
        return
    reported, got, kind, detail = export(prefix)
    if kind == "empty":
        log({"prefix": prefix, "state": "empty", "reported": reported})
        return
    if kind in ("file", "file_clean") and reported is not None and got == reported:
        log({"prefix": prefix, "state": "complete", "reported": reported, "trials": got, "count_line": detail})
        return
    if kind == "file_clean" and reported is None:  # WHO gave no count we can read: a file that ends cleanly counts as whole
        log({"prefix": prefix, "state": "complete", "reported": None, "trials": got, "check": "clean_end", "count_line": detail})
        return
    if len(prefix) >= MAX_LEN:
        log({"prefix": prefix, "state": "incomplete_leaf", "reported": reported, "trials": got, "kind": kind, "detail": detail})
        return
    log({"prefix": prefix, "state": "split", "reported": reported, "trials": got, "kind": kind, "detail": detail})
    (OUT / f"{prefix}.xml").unlink(missing_ok=True)
    for d in "0123456789":
        run(prefix + d)
        time.sleep(10)


for pre in sys.argv[2:]:
    run(pre)
print("ALL-DONE", flush=True)
