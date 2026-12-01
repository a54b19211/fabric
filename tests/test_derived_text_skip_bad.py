"""附件文字服务：一个坏附件只跳过它自己，不拖垮整个服务（孤立代理字符 \ud849 曾让服务反复崩溃 750 多次）。全部替身，不连库、不出网。"""

import contextlib
import hashlib
import json

from clean import derived_text


def test_scrub_replaces_lone_surrogate_everywhere():
    bad = "正文\ud849结尾"
    out = derived_text._scrub({"text": bad, "segments": [{"t": bad}], "n": 3})
    assert out == {"text": "正文�结尾", "segments": [{"t": "正文�结尾"}], "n": 3}
    out["text"].encode("utf-8")
    assert derived_text._scrub("干净的正文") == "干净的正文"


class FakeConn:
    def __init__(self, rows):
        self.rows, self.written, self.attempt_sql = list(rows), [], []

    def execute(self, stmt, params=None):
        if params and "status" in params:
            self.written.append(params)
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def begin_nested(self):
        yield


class FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    @contextlib.contextmanager
    def begin(self):
        yield self.conn


def run(monkeypatch, rows, parse):
    conn = FakeConn(rows)
    monkeypatch.setattr("store.records.fabric_engine", lambda: FakeEngine(conn))
    monkeypatch.setattr(derived_text, "_claim", lambda c, s, r, seen: conn.rows.pop(0) if conn.rows else None)
    monkeypatch.setattr(derived_text, "_parse", lambda c, facts: parse(facts))
    # _write 里查下一个 attempt 的那句：替身返回 1
    class One:
        def scalar_one(self):
            return 1
    real_execute = conn.execute
    conn.execute = lambda stmt, params=None: (real_execute(stmt, params), One())[1]
    out = derived_text.process(batch=5)
    return out, conn


def row(n):
    return {"version_id": f"{n:064x}", "source_id": "nmpa", "is_demo": False, "source_record_id": f"r{n}", "facts": {"n": n}}


def parsed(text, segments=None):
    return {"status": "parsed", "text": text, "parse_method": "mineru", "error": None, "file_ext": ".pdf",
            "attempts": [], "segments": segments or [], "locator_kind": "unavailable"}


def test_lone_surrogate_text_is_stored_not_fatal(monkeypatch):
    out, conn = run(monkeypatch, [row(1)], lambda f: parsed("甲\ud849乙", [{"quote": "\ud849"}]))
    assert out["parsed"] == 1
    w = conn.written[0]
    assert w["text"] == "甲�乙" and w["sha"] == hashlib.sha256("甲�乙".encode()).hexdigest()
    json.loads(w["segments"])[0]["quote"].encode("utf-8")


def test_one_bad_attachment_is_skipped_and_recorded(monkeypatch, capsys):
    def parse(facts):
        if facts["n"] == 1:
            raise UnicodeEncodeError("utf-8", "x", 0, 1, "boom")
        return parsed("好附件")

    out, conn = run(monkeypatch, [row(1), row(2)], parse)
    assert out["failed"] == 1 and out["parsed"] == 1
    bad, good = conn.written
    assert bad["status"] == "failed" and bad["error"] == "processing_error:UnicodeEncodeError" and bad["text"] == ""
    assert good["status"] == "parsed" and good["text"] == "好附件"
    assert "attachment_skipped" in capsys.readouterr().out
