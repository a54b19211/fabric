"""对外请求和一次读取的额度。

- get(url)：先等这个站点的限速间隔（fetch.rate），再发 GET；超时和 429 有界重试（retry_5xx=True 时 5xx 也重发），每次重发前重新等限速；
  单个响应超过 cap 字节就放弃（防内存）。返回普通的 httpx.Response（正文已读完）。
  openFDA（api.fda.gov）的请求另有两条（M37）：5xx 或超时同一个请求最多再发 2 次，间隔 5 秒、15 秒（retry_delays，睡眠走 pause，
  测试里可以换掉）；每个真发出去的请求（含重发）取一个按天的号（fetch.rate.take_daily），当天用完抛 Stop("daily_quota")，
  配了 DATAFABRIC_OPENFDA_KEY 就在请求参数里带上 api_key。
- wait(url)：用浏览器或 scrapling 打开页面之前调一次：只等限速、记一个请求。site_only(url) 是开浏览器时加的参数：
  页面上只有这个站点自己的请求发得出去。
- Budget：读取插件自己建一个、在自己的循环里调：存一条之前 take_record（读满了就停），要发请求之前
  check（到截止时间就停）；增量读取每读到一条父记录问一次 known（连续 known_stop 条已存且没变就停）。
- SENT：这个进程发了几个请求、读到多少字节、每种状态码各出现几次（"status"，如 {"200": 31, "404": 1}，连不上、超时记在
  "error" 下）。read_public 每次读取前清零（reset_sent），读完写进读取结果（requests、bytes、http_status）。
  每个直接发请求的地方都要记状态：get() 自己记；浏览器、scrapling 打开页面的地方用 note_page / note_error。
  一个进程同一时间只跑一次读取（RQ worker 一次一个作业），所以放在模块里就够了。
"""

from __future__ import annotations

import time
from urllib.parse import urlparse
from urllib.request import getproxies, proxy_bypass

import httpx

from fetch import rate

KNOWN = "reached_known"  # stop_reason：增量读取读到了已存且没变的原件
SENT = {"requests": 0, "bytes": 0, "status": {}, "list_requests": 0}
ERROR_KEY = "error"  # SENT["status"] 里连不上、超时、没拿到响应的计数键
# retry_5xx 时也重发的状态码：网关/服务暂时不可用（Europe PMC 的慢检索偶尔回一个 190 字节的非 200 错误页，
# 2026-11-19 一天 16 次，重发一般就好）。默认不重发 5xx：SEC 等来源的 5xx 原样交回
SERVER_ERRORS = frozenset({500, 502, 503, 504})
DAILY_QUOTA = "daily_quota"  # stop_reason：这个站点今天的请求数用完了（openFDA），续读位置给出，第二天接着读
OPENFDA_RETRY_DELAYS = (5, 15)  # openFDA 的 5xx 或超时：同一个请求最多再发 2 次，先等 5 秒再等 15 秒


class Stop(BaseException):
    """读满了、到点了、读到旧的了：reason 就是 stop_reason，已读到的保留。它是 BaseException，
    插件里 except Exception 的地方吞不掉它。"""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Budget:
    """一次读取的额度：最多存 max_records 条、deadline_seconds 秒后截止、增量读取时连续 known_stop 条已存就停。"""

    def __init__(self, request):
        self.source_id = request.source_id
        self.max_records, self.records = request.max_records, 0
        self.deadline = time.monotonic() + request.deadline_seconds
        self.known_stop, self.known_run = request.known_stop, 0

    def check(self):
        if time.monotonic() >= self.deadline:
            raise Stop("deadline")

    def need_record(self):
        """还能再存一条吗：读满了就停；顺便查截止时间。"""
        self.check()
        if self.records >= self.max_records:
            raise Stop("record_budget")

    def take_record(self, downloaded=False):
        """占一个名额。downloaded：这是一个已经下完的附件（M39-R10 第 4 条）：下完了的要存上，哪怕这时已经过了截止，不查截止；
        名额在下载之前查过了（need_record），中间没有别的版本插进来。"""
        if not downloaded:
            self.need_record()
        self.records += 1

    def known(self, item) -> bool:
        """增量读取：item 是不是库里已有且没变的（存了也不会多出版本）。连续 known_stop 条都是就停（reached_known）。
        item=None 是这一条没读到：不算已存，连续数清零。"""
        if not self.known_stop:
            return False
        from store import records  # 在这里才导入：store.records 导入了读取插件

        known = item is not None and records.stored_unchanged(self.source_id, item)
        self.known_run = self.known_run + 1 if known else 0
        if self.known_run >= self.known_stop:
            raise Stop(KNOWN)
        return known


def reset_sent():
    """一次读取开始前清零（状态码计数换成新的字典，不和上一次读取的结果共用）。"""
    SENT.update(requests=0, bytes=0, status={}, list_requests=0)


def note_list():
    """记一次列表或接口请求（翻页、跳页、openFDA 取一页；不含读正文和下附件）：回执的 list_requests。"""
    SENT["list_requests"] += 1


def note_status(code):
    """记一个响应的状态码（拿到了响应：不论是 200、404 还是 412）。"""
    key = str(int(code))
    SENT["status"][key] = SENT["status"].get(key, 0) + 1


def note_error():
    """记一个没拿到响应的请求（连不上、超时、浏览器打不开）。"""
    SENT["status"][ERROR_KEY] = SENT["status"].get(ERROR_KEY, 0) + 1


def note_page(page):
    """浏览器、scrapling 打开页面拿到的页面对象：记它最终那次响应的状态码（没有状态码的不记）。"""
    code = getattr(page, "status", None)
    if isinstance(code, int) and not isinstance(code, bool):
        note_status(code)


def wait(url):
    """发一个请求之前：等这个站点的限速间隔，记一个请求。"""
    rate.wait_for_url(url)
    SENT["requests"] += 1


def _env_proxy(url) -> bool:
    """这个网址按环境变量（HTTP_PROXY / HTTPS_PROXY，除去 NO_PROXY 里的主机）要走代理：浏览器也读这些变量。"""
    parts = urlparse(url)
    return bool(getproxies().get(parts.scheme)) and not proxy_bypass(parts.hostname or "")


def site_only(url, proxy=None) -> list[str]:
    """浏览器的启动参数（StealthyFetcher 的 extra_flags）：只解析这个站点自己的域名（url 的主机去掉开头的 www.，和它的
    子域），别的主机一律解析失败。页面上第三方的广告、统计脚本会拖住 load 事件：2026-11-13 实测 FiercePharma 的文章页不拦
    就 60 秒等不到 load（三次都超时），拦了 4 秒。经代理（NCCN）时域名由代理解析，这条不起作用，还会让浏览器连不上代理，
    所以不加；环境变量里配了代理、这个站点又不在 NO_PROXY 里时也一样（2026-11-17：服务的环境里有 HTTPS_PROXY，
    nmpa、cde、chictr 的浏览器读取全部 ERR_PROXY_CONNECTION_FAILED；国内站点另在 NO_PROXY 里写明直连）。"""
    if proxy or _env_proxy(url):
        return []
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return [f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {host}, EXCLUDE *.{host}"]


def pause(seconds):
    """重发前的等待。单独一个函数，测试里换掉就不用真等。"""
    time.sleep(seconds)


class _Resends:
    """一次 get 的重发安排：这次没成，要不要重发、先等几秒。
    老规则：超时马上重发，429（retry_5xx 时还有 5xx）先等 delay 秒（每次翻倍），都最多发 tries 次。
    给了 table（openFDA 的 5xx 或超时）：5xx 和超时按这张表依次等（表用完才算失败），不占 tries；429 仍按老规则。"""

    def __init__(self, tries, delay, table, retry_5xx, deadline):
        self.tries, self.delay, self.table = tries, delay, list(table or ())
        self.given, self.retry_5xx, self.deadline = table is not None, retry_5xx, deadline
        self.attempt = 1  # 老规则下已经发了几次

    def after_timeout(self):
        """超时：返回重发前等几秒（0 是马上重发），不重发返回 None。"""
        if self.given:
            return self._from_table()
        if self.attempt == self.tries:
            return None
        self.attempt += 1
        return 0.0  # 超时多半是这条连接没通（个别 CDN 节点会卡住）：换一条马上重发，间隔由限速保证

    def after_response(self, response):
        code = response.status_code
        if self.given and code in SERVER_ERRORS:
            return self._from_table()
        if not (code == 429 or (self.retry_5xx and code in SERVER_ERRORS)) or self.attempt == self.tries:
            return None
        wait = self.delay
        if self._late(wait):  # 等不到下一次了：把这个响应交回去
            return None
        self.delay, self.attempt = min(self.delay * 2, 60.0), self.attempt + 1
        return wait

    def _from_table(self):
        if not self.table or self._late(self.table[0]):
            return None
        return self.table.pop(0)

    def _late(self, wait) -> bool:
        return self.deadline is not None and time.monotonic() + wait >= self.deadline


def get(url, params=None, *, client=None, headers=None, cap=8 * 1024 * 1024, timeout=20.0, tries=None,
        deadline=None, retry_5xx=False, retry_delays=None) -> httpx.Response:
    """GET url。限速、重发、状态码计数都在 _request 里，post_form 走同一条路。见 _request。"""
    return _request("GET", url, params, None, client=client, headers=headers, cap=cap, timeout=timeout, tries=tries,
                    deadline=deadline, retry_5xx=retry_5xx, retry_delays=retry_delays)


def post_form(url, data, *, client=None, headers=None, cap=8 * 1024 * 1024, timeout=20.0, tries=None,
              deadline=None, retry_5xx=False) -> httpx.Response:
    """POST 表单（application/x-www-form-urlencoded）。和 get 同一个限速门、同一份请求和状态码计数、同样的超时和 429 重发（M50：巨潮的公告列表接口是 POST）。"""
    return _request("POST", url, None, data, client=client, headers=headers, cap=cap, timeout=timeout, tries=tries,
                    deadline=deadline, retry_5xx=retry_5xx, retry_delays=None)


def _request(method, url, params, data, *, client, headers, cap, timeout, tries, deadline, retry_5xx, retry_delays) -> httpx.Response:
    """发 url。每次发之前等限速；超时或 429（retry_5xx 时还有 5xx）最多发 tries 次（默认 1 + APP.TASK_RETRIES），之后先等
    APP.TASK_RETRY_DELAY 秒（每次翻倍）。deadline（time.monotonic() 的值）到了就不再发，抛 Stop("deadline")；
    429 之后等不到下一次了，就把这个 429 交回去。响应超过 cap 字节抛 ValueError("response_too_large")。
    client 不给就临时开一个（跟随重定向）。
    openFDA（api.fda.gov）：retry_delays 不给就用 OPENFDA_RETRY_DELAYS（5xx、超时按它重发）；每个真发出去的请求取一个按天的号，
    用完抛 Stop("daily_quota")；配了 DATAFABRIC_OPENFDA_KEY 就带上 api_key（密钥不出现在网址、日志里）。"""
    from settings import APP

    tries = tries or 1 + max(0, APP.TASK_RETRIES)
    delay = min(max(float(APP.TASK_RETRY_DELAY), 0.0), 60.0)
    openfda = rate.is_openfda(url)
    if openfda and retry_delays is None:
        retry_delays = OPENFDA_RETRY_DELAYS
    if openfda and rate.openfda_key():  # 给了参数就加在参数里；网址自带查询串（续读用的下一页地址）就加在网址上，不覆盖它
        if params:
            params = {**params, "api_key": rate.openfda_key()}
        else:
            url = str(httpx.URL(url).copy_merge_params({"api_key": rate.openfda_key()}))
    resends = _Resends(tries, delay, retry_delays, retry_5xx, deadline)
    own = client is None
    client = client or httpx.Client(follow_redirects=True)
    try:
        while True:
            rate.wait_for_url(url)
            if deadline is not None and time.monotonic() >= deadline:
                raise Stop("deadline")
            if not rate.take_daily(url):
                raise Stop(DAILY_QUOTA)
            SENT["requests"] += 1
            try:
                response = _read(client, url, params, headers, cap, timeout, method, data)
            except httpx.TimeoutException:
                note_error()
                wait = resends.after_timeout()
                if wait is None:
                    raise
            except httpx.HTTPError:
                note_error()
                raise
            else:
                wait = resends.after_response(response)
                if wait is None:
                    return response
            if wait:
                pause(wait)
    finally:
        if own:
            client.close()


def _read(client, url, params, headers, cap, timeout, method="GET", data=None) -> httpx.Response:
    """发一次，边读边数字节，超过 cap 就放弃。读到的是解压后的正文，所以交回的响应去掉 content-encoding。"""
    body = bytearray()
    with client.stream(method, url, params=params, data=data, headers=headers, timeout=timeout) as response:
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > cap:
            note_status(response.status_code)  # 拿到了响应，只是太大不要
            raise ValueError("response_too_large")
        for chunk in response.iter_bytes():
            body.extend(chunk)
            SENT["bytes"] += len(chunk)
            if len(body) > cap:
                note_status(response.status_code)
                raise ValueError("response_too_large")
    note_status(response.status_code)
    kept = [(key, value) for key, value in response.headers.multi_items() if key.lower() != "content-encoding"]
    return httpx.Response(response.status_code, headers=kept, content=bytes(body), request=response.request)


OPEN_RETRY_SECONDS = 5  # 浏览器打开页面超时或连不上，等几秒再试一次（M39-R13）


def is_open_failure(exc) -> bool:
    """浏览器打开页面没拿到响应：超时、连不上（net::ERR_…）。带状态码的回应（412、403、被拒绝）不是这一种，解析错、选择器找不到等也不是。"""
    message = str(exc)
    if "ERR_HTTP_RESPONSE_CODE_FAILURE" in message:  # 拿到了带状态码的响应，是站点的答复
        return False
    return type(exc).__name__ == "TimeoutError" or "net::ERR_" in message or message.lstrip().startswith(("Page.goto: Timeout", "Timeout"))


def open_again(action, url, listed=False):
    """浏览器打开一个页面（列表页、详情页都算）：action() 打开它并返回结果。超时或连不上，等 OPEN_RETRY_SECONDS 秒，在同一段里再打开一次，
    每个页面只多这一次（这一段的截止照旧管着：之后读取层的检查会停）。第二次成了接着读；第二次还不成，原样抛出，照原来的做法处理。
    不重试：带状态码的回应、解析错、翻页跳页选年度这些页面里的操作（它们不走这里）。每一次失败都记一个 error（http_status 里照实看得到）；
    失败的原样异常由这里记，调用方不再记。listed：这是列表页，再打开时也记一次列表请求。"""
    for attempt in (1, 2):
        try:
            return action()
        except Exception as exc:
            note_error()
            if attempt == 2 or not is_open_failure(exc):
                raise
            time.sleep(OPEN_RETRY_SECONDS)
            wait(url)
            if listed:
                note_list()
