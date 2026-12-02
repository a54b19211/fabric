"""PDF 来的正文暂不进知识库（store.index_publication.HOLD_PDF_TEXT）：入队、补名额、上传三处都挡。不连库。"""

from contextlib import contextmanager

import pytest

from store import index_publication as ip


class Stop(Exception):
    pass


class Conn:
    """enqueue_versions 的头两步：读启用的目标；之后再查库就说明没被挡住。"""

    def __init__(self, key):
        self.key = key

    def execute(self, statement, params=None):
        if "FROM index_targets WHERE enabled" in str(statement):
            return [(self.key,)]
        raise Stop(str(statement)[:40])


TARGET = ip.IndexTarget(source_instance="i", source_id="cde", is_demo=False, knowledge_base_id="kb",
                        source_scope="cn_regulatory")


def artifacts(*vids):
    return {v: {"body": "正文"} for v in vids}


def test_pdf_versions_never_reach_the_queue(monkeypatch):
    monkeypatch.setattr(ip, "current_artifacts", lambda conn, ids: artifacts("pdf1", "pdf2"))
    monkeypatch.setattr(ip, "pdf_versions", lambda conn, ids: {"pdf1", "pdf2"})
    assert ip.enqueue_versions(Conn(TARGET.key()), ["pdf1", "pdf2"], configured=[TARGET]) == 0


def test_non_pdf_versions_go_on_to_be_queued(monkeypatch):
    monkeypatch.setattr(ip, "current_artifacts", lambda conn, ids: artifacts("pdf1", "web1"))
    monkeypatch.setattr(ip, "pdf_versions", lambda conn, ids: {"pdf1"})
    seen = {}
    monkeypatch.setattr(ip, "_identifiers", lambda conn, arts: seen.setdefault("ids", sorted(arts)) and {})
    with pytest.raises(Stop):
        ip.enqueue_versions(Conn(TARGET.key()), ["pdf1", "web1"], configured=[TARGET])
    assert seen["ids"] == ["web1"]


def test_pdf_check_is_off_only_when_the_hold_is_lifted(monkeypatch):
    class Never:
        def execute(self, *a, **k):
            raise AssertionError("no query when the hold is lifted")
    monkeypatch.setattr(ip, "HOLD_PDF_TEXT", False)
    assert ip.pdf_versions(Never(), ["v"]) == set()
    assert ip.HOLD_PDF_TEXT is False


def test_the_hold_is_on_by_default():
    assert ip.HOLD_PDF_TEXT is True
    assert "lower(file_ext)='.pdf'" in ip._PDF_VERSIONS


def test_sampling_skips_pdf_versions():
    assert ":hold_pdf AND EXISTS" in ip._NEWEST_UNSAMPLED and "lower(a.file_ext)='.pdf'" in ip._NEWEST_UNSAMPLED


def test_a_queued_pdf_entry_is_stopped_before_upload(monkeypatch):
    class Client:
        def status(self, pid):
            raise AssertionError("must not contact the bridge")

        def publish(self, body):
            raise AssertionError("must not upload")

    @contextmanager
    def begin():
        yield object()

    class Engine:
        def begin(self):
            return begin()

    monkeypatch.setattr(ip.records, "fabric_engine", lambda: Engine())
    monkeypatch.setattr(ip, "pdf_versions", lambda conn, ids: set(ids))
    out = ip._publish({"version_id": "pdf1", "artifact_key": "k", "piece": None, "remote_id": "p", "id": "j"}, Client())
    assert out["state"] == "blocked" and out["error"]["code"] == "index_pdf_held"
