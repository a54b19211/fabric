"""PDF 解析质量门（clean/parse_gate.py）：文种和通道怎么分、发布状态、表格遮挡不动偏移、接口出口。不连库。"""
from contextlib import contextmanager

from clean import parse_gate


def test_doc_kind_and_channel():
    assert parse_gate.doc_kind("hkex", parent_summary="財務報表/環境、社會及管治資料 - [年報]") == "港股定期报告"
    assert parse_gate.doc_kind("hkex", parent_summary="公告及通告 - [內幕消息]") == "港股公告"
    assert parse_gate.doc_kind("cninfo", parent_title="2024年年度报告") == "A股定期报告"
    assert parse_gate.doc_kind("cninfo", parent_title="北京某公司董事会审计委员会年报工作规程") == "A股公告"
    assert parse_gate.doc_kind("cde_zdyz") == "指导原则"
    assert parse_gate.doc_kind("fda_warning_letters") == "其他"
    assert parse_gate.channel("reused_same_sha256:pypdf_text") == "pypdf_text"
    assert parse_gate.channel("mineru_cloud") == "mineru_cloud"


def test_decide_states(monkeypatch):
    # 刹车：产品认可之前，抽检达标的格也暂缓
    measured = parse_gate.decide("港股定期报告", "mineru_cloud", "parsed")
    assert measured["status"] == "暂缓" and "产品认可" in measured["reason"]
    monkeypatch.setitem(parse_gate.BODY_PASS, ("港股定期报告", "mineru_cloud"), "产品认可")
    ok = parse_gate.decide("港股定期报告", "mineru_cloud", "parsed")
    assert ok["status"] == "过门" and ok["tables"] == "未过门"
    assert parse_gate.decide("港股公告", "pypdf_text", "parsed")["status"] == "暂缓"
    # 新通道（本地 MinerU）、没抽检过的文种一律暂缓
    assert parse_gate.decide("港股定期报告", "mineru", "parsed")["status"] == "暂缓"
    assert parse_gate.decide("其他", "mineru_cloud", "parsed")["status"] == "暂缓"
    assert parse_gate.decide("A股定期报告", "pypdf_text", "incomplete")["status"] == "失败"


def test_mask_tables_keeps_offsets():
    body = "第一段。\n\n| 项目 | 金额 |\n| --- | --- |\n| 收入 | 100 |\n\n第二段。"
    masked = parse_gate.mask_tables(body, [{"start": 0, "end": len(body), "page": 3}])
    assert len(masked) == len(body)
    assert masked.index("第二段") == body.index("第二段")
    assert "收入" not in masked and "100" not in masked
    assert "表格未过质量门" in masked and "第 3 页" in masked
    assert parse_gate.mask_tables("没有表格。") == "没有表格。"


def test_apply():
    held = parse_gate.decide("港股公告", "pypdf_text", "parsed")
    passed = {**parse_gate.decide("A股定期报告", "pypdf_text", "parsed"), "status": "过门"}
    body = "正文。\n| a | b |\n| --- | --- |"
    assert parse_gate.apply(None, body) == body  # 不归门管
    assert parse_gate.apply(held, body) is None
    assert "| a |" not in parse_gate.apply(passed, body)


def test_screen_holds_and_masks(monkeypatch):
    held = parse_gate.decide("港股公告", "pypdf_text", "parsed")
    passed = {**parse_gate.decide("A股定期报告", "pypdf_text", "parsed"), "status": "过门"}
    body = "正文。\n| a | b |\n| --- | --- |"
    result = {"versions": {
        "h": {"state": "processed", "clean": {"text": body, "segments": [], "text_sha256": "x"}, "quality": None},
        "p": {"state": "processed", "clean": {"text": body, "segments": []}},
        "n": {"state": "processed", "clean": {"text": body}},  # 不是 PDF 附件
    }}

    class Conn:
        def execute(self, *a, **k):
            return None

    @contextmanager
    def begin():
        yield Conn()

    class Engine:
        pass

    engine = Engine()
    engine.begin = begin
    monkeypatch.setattr("store.records.fabric_engine", lambda: engine)
    monkeypatch.setattr(parse_gate, "gates", lambda conn, ids: {"h": held, "p": passed})
    out = parse_gate.screen(result, nested=True)["versions"]
    assert out["h"]["state"] == parse_gate.HELD_STATE and "text" not in out["h"]["clean"]
    assert out["h"]["quality"]["level"] == "隔离"
    assert out["p"]["state"] == "processed" and "| a |" not in out["p"]["clean"]["text"]
    assert out["n"]["clean"]["text"] == body and "parse_gate" not in out["n"]


def test_fda_crl_is_gated():
    kind, chan = parse_gate.PDF_TEXT_SOURCES["fda_crl"]
    assert parse_gate.decide(kind, chan, "parsed")["status"] == "暂缓"
