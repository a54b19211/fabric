"""存量清零的 ocr 通道（12-02）：mode=local 只走自部署 MinerU、不走云端；连不上/超时/5xx 记 deferred；本机全局单路。
替身，不联网、不连库。"""

import hashlib
import threading
import time

import httpx
import pytest

from clean import attachment_parse as ap
from clean import mineru_local

PDF = b"%PDF-1.4\nsynthetic\n%%EOF\n"


def stored(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    return {"store_path": str(path), "sha256": hashlib.sha256(content).hexdigest(), "file_ext": "." + name.rsplit(".", 1)[1]}


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setenv("DATAFABRIC_MINERU_CLOUD_TOKEN", "synthetic")
    monkeypatch.setenv("DATAFABRIC_MINERU_MODE", "cloud")  # 服务环境是云端：mode=local 的这一份照样不走云端
    monkeypatch.setattr(ap, "_mineru_cloud", lambda p: seen.append("cloud") or {"success": True, "markdown": "云", "error": ""})
    monkeypatch.setattr(mineru_local, "parse", lambda p, **kw: seen.append(("local", kw["timeout"])) or
                        {"success": True, "markdown": "本地 OCR 正文", "error": ""})
    monkeypatch.setattr(ap, "_doc_to_pdf", lambda p: seen.append("convert") or p)
    monkeypatch.setattr(ap, "_office_doc", lambda p: {"success": False, "markdown": "", "error": "x"})
    return seen


def test_local_mode_goes_to_self_hosted_not_cloud(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("DATAFABRIC_MINERU_TIMEOUT", "7200")
    out = ap.parse_file(**stored(tmp_path, "x.pdf", PDF), mode="local")
    assert out["status"] == "parsed" and out["parse_method"] == "mineru" and calls == [("local", 7200.0)]
    calls.clear()
    out = ap.parse_file(**stored(tmp_path, "x.doc", b"\xd0\xcf\x11\xe0synthetic"), mode="local")
    assert out["parse_method"] == "libreoffice_pdf+mineru" and calls == ["convert", ("local", 7200.0)]
    calls.clear()
    out = ap.parse_file(**stored(tmp_path, "y.pdf", PDF))  # 不给 mode：照环境（云端）
    assert out["parse_method"] == "mineru_cloud" and calls == ["cloud"] and ap._MODE_OVERRIDE[0] is None


def test_off_mode_never_calls_mineru(tmp_path, calls):
    out = ap.parse_file(**stored(tmp_path, "x.pdf", PDF), mode="off")
    assert out["status"] != "parsed" and calls == []  # 合成文件 pypdf 读不了；text 通道见 test_derived_text_skip_bad


def test_unavailable_self_hosted_defers_in_local_mode_only(tmp_path, calls, monkeypatch):
    monkeypatch.setattr(mineru_local, "parse", lambda p, **kw: {"success": False, "markdown": "", "error": "ReadTimeout:",
                                                                 "unavailable": True})
    out = ap.parse_file(**stored(tmp_path, "x.pdf", PDF), mode="local")
    assert out["status"] == "deferred" and calls == []
    out = ap.parse_file(**stored(tmp_path, "x.pdf", PDF), mode="")  # 旧的默认做法：自部署失败照旧换云端
    assert out["parse_method"] == "mineru_cloud"


def test_transport_error_and_5xx_are_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAFABRIC_MINERU_LOCK", str(tmp_path / "lock"))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(PDF)

    def refuse(*a, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refuse)
    assert mineru_local.parse(str(pdf), base="http://mineru.invalid")["unavailable"] is True

    def server_error(*a, **kw):
        return httpx.Response(500, request=httpx.Request("POST", "http://mineru.invalid/file_parse"))

    monkeypatch.setattr(httpx, "post", server_error)
    assert mineru_local.parse(str(pdf), base="http://mineru.invalid")["unavailable"] is True

    def bad_request(*a, **kw):
        return httpx.Response(400, request=httpx.Request("POST", "http://mineru.invalid/file_parse"))

    monkeypatch.setattr(httpx, "post", bad_request)
    assert "unavailable" not in mineru_local.parse(str(pdf), base="http://mineru.invalid")


def test_single_flight_one_request_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAFABRIC_MINERU_LOCK", str(tmp_path / "lock"))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(PDF)
    state = {"now": 0, "max": 0}

    def post(*a, **kw):
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        state["now"] -= 1
        return httpx.Response(200, json={"results": {"a": {"md_content": "x"}}},
                              request=httpx.Request("POST", "http://mineru.invalid/file_parse"))

    monkeypatch.setattr(httpx, "post", post)
    threads = [threading.Thread(target=mineru_local.parse, args=(str(pdf),), kwargs={"base": "http://mineru.invalid"})
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["max"] == 1


def test_waits_for_other_clients_then_gives_up(tmp_path, monkeypatch):
    """别的机器上的请求还在算：先等；一直忙就不发，记 unavailable。"""
    monkeypatch.setenv("DATAFABRIC_MINERU_LOCK", str(tmp_path / "lock"))
    monkeypatch.setenv("DATAFABRIC_MINERU_WAIT_IDLE", "30")
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(PDF)
    answers = iter([{"processing_tasks": 1, "queued_tasks": 0}, {"processing_tasks": 0, "queued_tasks": 0}])
    req = httpx.Request("GET", "http://mineru.invalid/health")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json=next(answers), request=req))
    monkeypatch.setattr(mineru_local.time, "sleep", lambda s: None)
    posted = []
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: posted.append(1) or httpx.Response(
        200, json={"results": {"a": {"md_content": "x"}}}, request=req))
    assert mineru_local.parse(str(pdf), base="http://mineru.invalid")["success"] and posted == [1]
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json={"processing_tasks": 1}, request=req))
    clock = iter(range(0, 1000, 20))
    assert not mineru_local.server_idle("http://mineru.invalid", 30, sleep=lambda s: None, now=lambda: next(clock))
    monkeypatch.setattr(mineru_local, "server_idle", lambda base, wait: False)
    out = mineru_local.parse(str(pdf), base="http://mineru.invalid")
    assert out["unavailable"] is True and out["error"] == "server_busy" and posted == [1]
