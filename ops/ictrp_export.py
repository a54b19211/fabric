"""WHO ICTRP 导出 ChiCTR 登记（主人 12-02 在项目经理会话同意接受使用条款：免费、学术非商用可存、注明来源和处理日期、禁止商用）。
一个会话、一个读者、每步间隔数秒；遇验证码、拒绝、非 200 就停。
用法：python3 ictrp_export.py <检索式，如 ChiCTR25*> <输出 csv 路径> [--explore]"""
import html
import http.cookiejar
import re
import sys
import time
import urllib.parse
import urllib.request

BASE = "https://trialsearch.who.int/"
GAP = 5
query, out = sys.argv[1], sys.argv[2]
explore = "--explore" in sys.argv

jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),
                                 urllib.request.ProxyHandler({"https": "http://127.0.0.1:7890"}))
op.addheaders = [("User-Agent", "Mozilla/5.0 (academic research; BioRadar registry coverage check)")]


def fetch(url, data=None):
    time.sleep(GAP)
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    r = op.open(url, data=body, timeout=180)
    raw = r.read()
    ctype = r.headers.get("Content-Type", "")
    if r.status != 200:
        sys.exit(f"stop: HTTP {r.status}")
    return r.geturl(), ctype, raw


def form_state(page):
    action = re.search(r'<form[^>]*action="([^"]+)"', page)
    fields = {}
    for m in re.finditer(r"<input[^>]*>", page):
        tag = m.group(0)
        name = re.search(r'name="([^"]+)"', tag)
        if not name:
            continue
        typ = (re.search(r'type="([^"]+)"', tag) or [None, "text"])[1].lower()
        val = re.search(r'value="([^"]*)"', tag)
        if typ in ("hidden",):
            fields[name.group(1)] = html.unescape(val.group(1)) if val else ""
    buttons = {}
    for m in re.finditer(r"<input[^>]*type=\"submit\"[^>]*>", page):
        tag = m.group(0)
        n = re.search(r'name="([^"]+)"', tag)
        v = re.search(r'value="([^"]*)"', tag)
        if n:
            buttons[n.group(1)] = html.unescape(v.group(1)) if v else ""
    return (html.unescape(action.group(1)) if action else None), fields, buttons


def check(page):
    low = page.lower()
    if "captcha" in low or "access denied" in low or "forbidden" in low:
        sys.exit("stop: captcha or refusal on page")


url, _, raw = fetch(BASE + "Default.aspx")
page = raw.decode("utf-8", "replace")
check(page)
action, fields, buttons = form_state(page)
fields.update({"TextBox1": query, "Button1": "Search"})
url, ctype, raw = fetch(urllib.parse.urljoin(url, action), fields)
page = raw.decode("utf-8", "replace")
check(page)
action, fields, buttons = form_state(page)
title = re.search(r"<title>(.*?)</title>", page, re.S)
print("step2", url, (title.group(1).strip() if title else ""), "buttons:", buttons)
agree = next((n for n, v in buttons.items() if "agree" in v.lower()), None)
if agree:
    fields[agree] = buttons[agree]
    url, ctype, raw = fetch(urllib.parse.urljoin(url, action), fields)
    page = raw.decode("utf-8", "replace")
    check(page)
    action, fields, buttons = form_state(page)
    title = re.search(r"<title>(.*?)</title>", page, re.S)
    print("step3 agreed", url, (title.group(1).strip() if title else ""), "buttons:", buttons)
count = re.search(r"([\d,]+)\s+records?\s+for\s+([\d,]+)\s+trials?", page, re.I) or re.search(r"([\d,]+)\s+(?:records|trials)", page, re.I)
print("count text:", count.group(0) if count else None)
if explore:
    open(out + ".html", "w", encoding="utf-8").write(page)
    sys.exit(0)
exp = next((n for n, v in buttons.items() if "all trials" in v.lower()), None) or \
    next((n for n, v in buttons.items() if "csv" in v.lower()), None)
if not exp:
    sys.exit("stop: no export button")
print("export via", exp, buttons[exp])
fields[exp] = buttons[exp]
url, ctype, raw = fetch(urllib.parse.urljoin(url, action), fields)
if "html" in ctype.lower():
    open(out + ".err.html", "wb").write(raw)
    sys.exit(f"stop: export returned html ({len(raw)} bytes), saved {out}.err.html")
open(out, "wb").write(raw)
print("saved", out, len(raw), "bytes", ctype)
