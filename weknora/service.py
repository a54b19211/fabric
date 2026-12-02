"""Fixed-version publication and feature facade over the deployed WeKnora API."""
import hashlib
import json
import math
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import HTTPException

from .storage import IndexStore, Journal

# v2 (2026-11-17): the uploaded text is the content itself (no "Fabric fixed version" first line, so
# indexed_text_sha256 == content_sha256), the file is named by the real title, no per-document summary
CONTRACT = "weknora-kdd-v2"
IDENTITY_FIELDS = ("source_instance", "source_id", "source_record_id", "version_id", "raw_sha256")
AGGREGATION = "mean_l2_normalized_enabled_text_chunks_v1"

def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(value).hexdigest()

class UpstreamError(HTTPException):
    """A WeKnora request that did not succeed: the upstream HTTP status (None when the outcome is unknown) and a
    reason category (upstream code and message, or transport/invalid_response) - never content or credentials."""

    def __init__(self, detail, upstream_status=None, reason=""):
        super().__init__(502, detail)
        self.upstream_status, self.reason = upstream_status, reason


def wire(value):
    """A metadata value as WeKnora stores it (map[string]string): structured values as one canonical JSON string."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return value


# Statuses that prove WeKnora refused an upload before creating anything; only these allow a second upload.
# 408, 429, 5xx, gateway and any other status leave the outcome unknown.
REFUSED_BEFORE_CREATION = frozenset({400, 401, 403, 404, 405, 411, 413, 414, 415, 422})
KNOWN_UPSTREAM_MESSAGES = frozenset({"Invalid metadata format"})


def upstream_reason(response):
    """A bounded category: the upstream error code (flat or nested under "error") and only a known message.
    Free text and details may carry source content and are never kept."""
    reason = "http_" + str(response.status_code)
    try:
        body = response.json()
    except ValueError:
        return reason
    err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else body
    if not isinstance(err, dict):
        return reason
    code, message = err.get("code"), err.get("message")
    if isinstance(code, (int, str)) and not isinstance(code, bool) and str(code).isascii() \
            and 0 < len(str(code)) <= 32 and all(c.isalnum() or c in "_.-" for c in str(code)):
        reason = "code" + str(code)
    if isinstance(message, str) and message in KNOWN_UPSTREAM_MESSAGES:
        reason += " " + message
    return reason


def identity(value):
    out = {k: value[k] for k in IDENTITY_FIELDS}
    if value.get("artifact_key"):
        out["artifact_key"] = value["artifact_key"]
    if value.get("piece"):
        out["piece"] = value["piece"]
    return out

def publication_id(value):
    # artifact_key absent: exactly the weknora-kdd-v1 identity, so existing publications keep their IDs.
    parts = [value["knowledge_base_id"], *[value[k] for k in IDENTITY_FIELDS[:-1]]]
    if value.get("artifact_key"):
        parts.append(value["artifact_key"])
    if value.get("piece"):
        piece = value["piece"]
        parts.append([piece["rule"], piece["index"], piece["start"], piece["end"], piece["sha256"]])
    return digest(parts)

def file_name(title):
    """The upload's file name: WeKnora names the document by it and puts it in front of every embedded chunk, so it
    is the real title (path separators and control characters out, at most 180 UTF-8 bytes) plus ".md"."""
    stem = " ".join(re.sub(r"[\\/\x00-\x1f\x7f]", " ", title).split()).strip(". ")
    while len(stem.encode()) > 180:
        stem = stem[:-1]
    return (stem or "untitled") + ".md"


def compact_metadata(meta):
    """Fabric retrieval metadata as one native metadata value (at most 1000 characters; when it does not fit,
    identifiers, then the parent title, then the title are dropped - the title is also the document name).
    Descriptive only: not identity, not part of conflict checks; the full value stays in the receipt journal and
    is returned with hits."""
    if not meta:
        return None
    value = dict(meta)
    for drop in (None, "identifiers", "parent_title", "title"):
        value.pop(drop, None)
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if len(text) <= 1000:
            return text
    return None

# These are credentials, not identities of embedding/rerank configuration.
# Do not put them in a public descriptor or make rotation invalidate vectors.
_MODEL_CREDENTIAL_KEYS = frozenset({
    "api_key", "x_api_key", "authorization", "proxy_authorization", "app_id", "app_secret",
    "secret", "password", "token", "access_token", "refresh_token", "x_token", "x_auth_token", "cookie",
})


def _semantic_options(values, *, headers=False):
    return {(key.lower() if headers else key): value for key, value in (values or {}).items()
            if key.lower().replace("-", "_") not in _MODEL_CREDENTIAL_KEYS}


def model_configuration_fingerprint(model):
    """Compare the pinned provider configuration, never a model weights revision."""
    params = model.get("parameters") or {}
    endpoint = urlsplit((params.get("base_url") or "").strip())
    host = (endpoint.hostname or "").lower()
    if ":" in host:
        host = "[" + host + "]"
    port = endpoint.port
    if port is not None and (endpoint.scheme.lower(), port) not in (("http", 80), ("https", 443)):
        host += ":" + str(port)
    query = [(key, value) for key, value in parse_qsl(endpoint.query, keep_blank_values=True)
             if key.lower().replace("-", "_") not in _MODEL_CREDENTIAL_KEYS]
    base_url = urlunsplit((endpoint.scheme.lower(), host, endpoint.path.rstrip("/"), urlencode(query), ""))
    embedding = params.get("embedding_parameters") or {}
    return digest({
        "model_id": model["id"], "model_name": model["name"],
        "type": str(model.get("type") or "").lower(), "source": str(model.get("source") or "").lower(),
        "provider": str(params.get("provider") or model.get("provider") or "").lower(),
        "base_url": base_url, "interface_type": params.get("interface_type") or "",
        "parameter_size": params.get("parameter_size") or "", "supports_vision": bool(params.get("supports_vision", False)),
        "embedding_parameters": {
            "dimension": int(embedding.get("dimension", model.get("dimension") or 0)),
            "truncate_prompt_tokens": int(embedding.get("truncate_prompt_tokens", 0)),
            "supports_dimension_override": bool(embedding.get("supports_dimension_override", False)),
        },
        "extra_config": _semantic_options(params.get("extra_config")),
        "custom_headers": _semantic_options(params.get("custom_headers"), headers=True),
    })

def model_descriptor(model):
    params = model.get("parameters", {})
    stamp = model["updated_at"]
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    stamp = stamp.astimezone(timezone.utc).isoformat()
    out = {"model_id": model["id"], "model_name": model["name"],
           "provider": model.get("provider") or params.get("provider") or model["source"],
           "dimension": int(model.get("dimension") or params.get("embedding_parameters", {}).get("dimension", 0)),
           "configuration_updated_at": stamp, "artifact_version": None}
    out["model_version"] = "configuration:" + digest(out)
    return out

def aggregate(vectors):
    if not vectors or not vectors[0]:
        raise ValueError("no vectors")
    dim = len(vectors[0])
    total = [0.0] * dim
    for vector in vectors:
        if len(vector) != dim or any(not math.isfinite(x) for x in vector):
            raise ValueError("invalid vector dimensions or values")
        norm = math.sqrt(sum(x*x for x in vector))
        if not norm:
            raise ValueError("zero vector")
        for i, value in enumerate(vector):
            total[i] += value / norm / len(vectors)
    norm = math.sqrt(sum(x*x for x in total))
    if not norm:
        raise ValueError("zero aggregate")
    return [x / norm for x in total]

# inspection reasons that leave the binding pending (Fabric replays the publication until it is bound)
UNBOUND = frozenset({"source_binding_mismatch", "index_text_mismatch", "display_title_pending"})
MAX_CANDIDATES = 60  # hits per channel from one whole-knowledge-base hybrid-search call


class Service:
    def __init__(self, config_path, client=None, store=None):
        self.config_path = Path(config_path)
        self.cfg = self.config()
        self.journal = Journal(self.cfg["journal_path"])
        self.store = store or IndexStore(self.cfg["db"])
        self.client = client or httpx.Client(timeout=45, follow_redirects=False)
        self.write_lock = threading.RLock()

    def config(self):
        return json.loads(self.config_path.read_text())

    def authorize(self, kb, scope, source=None, *, is_demo=False):
        # Reload the source mapping so a permission removal applies immediately.
        cfg = self.config()
        if is_demo != (kb in cfg.get("demo_kb_ids", [])):
            raise HTTPException(403, "simulation status does not match the configured knowledge base")
        if kb not in cfg["allowed_kb_ids"]:
            raise HTTPException(403, "knowledge base is outside configured access")
        mappings = [m for m in cfg["source_mappings"] if m["knowledge_base_id"] == kb and scope in m["scopes"]]
        if source is not None:
            mappings = [m for m in mappings if m["source_instance"] == source["source_instance"] and m["source_id"] == source["source_id"]]
        if not mappings:
            raise HTTPException(403, "source and scope are outside configured access")

    def request(self, method, path, **kwargs):
        try:
            response = self.client.request(method, self.cfg["upstream_url"] + path,
                headers={"X-API-Key": self.cfg["upstream_api_key"]}, **kwargs)
        except httpx.HTTPError:
            raise UpstreamError("WeKnora request outcome unavailable", None, "transport") from None
        if response.status_code not in (200,201,202,204,409):
            raise UpstreamError(f"WeKnora returned HTTP {response.status_code}", response.status_code,
                                upstream_reason(response))
        try:
            result = response.json()
        except ValueError:
            raise UpstreamError("WeKnora returned an invalid response", None, "invalid_response") from None
        if response.status_code == 409:
            return result
        if result.get("success") is False:
            raise UpstreamError("WeKnora rejected operation", response.status_code, upstream_reason(response))
        return result

    def get_document(self, kid):
        return self.request("GET", "/api/v1/knowledge/" + quote(kid, safe=""))["data"]

    def configured_model(self, kind):
        model_id = "builtin-embedding-default" if kind == "embedding" else "builtin-rerank-default"
        return next(m for m in self.cfg["models"] if m["id"] == model_id)

    def check_model(self, kind):
        configured = self.configured_model(kind)
        current = self.store.model(configured["id"])
        try:
            matches = current and model_configuration_fingerprint(current) == model_configuration_fingerprint(configured)
        except (KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise HTTPException(409, "model configuration changed; refresh the pinned service configuration")
        # Keep the original snapshot descriptor and credentials. A bookkeeping
        # timestamp refresh must not rewrite existing publication provenance.
        return configured

    def prepare(self, req):
        value = req.model_dump(exclude_none=True)
        self.authorize(value["knowledge_base_id"], value["source_scope"], value, is_demo=value.get("is_demo", False))
        if len(value["content"].encode()) > 2000000:
            raise HTTPException(400, "content exceeds byte limit")
        for k in IDENTITY_FIELDS[:-1]:
            if value["raw_locator"][k] != value[k]:
                raise HTTPException(400, "raw locator does not match the fixed identity")
        checksum = digest(value["content"].encode())
        if value.get("content_sha256") and checksum != value["content_sha256"]:
            raise HTTPException(400, "content_sha256 mismatch")
        if value.get("piece") and (value["piece"]["sha256"] != checksum or value["piece"]["chars"] != len(value["content"])):
            raise HTTPException(400, "piece does not match the uploaded content")
        value["content_sha256"] = checksum
        locator_text = json.dumps(value["raw_locator"], ensure_ascii=False, separators=(",", ":"))
        if len(locator_text.encode()) > 1000:
            raise HTTPException(400, "raw_locator exceeds upstream metadata byte limit")
        return value

    def metadata(self, value, pid):
        extra = compact_metadata(value.get("metadata"))
        return {**{k: wire(v) for k, v in identity(value).items()},
                **({"is_demo": str(value["is_demo"]).lower()} if "is_demo" in value else {}),
                "source_scope": value["source_scope"],
                "raw_locator": json.dumps(value["raw_locator"], ensure_ascii=False, separators=(",", ":")),
                "publication_id": pid, "content_sha256": value["content_sha256"],
                "indexed_text_sha256": value["indexed_text_sha256"], "source_status": "active",
                "contract_version": CONTRACT, **({"fabric_metadata": extra} if extra else {})}

    def recover(self, row):
        """An upload whose outcome is unknown is found back by the publication_id WeKnora stored in the document's
        metadata (read-only, in the WeKnora database) - the file name is the title now and identifies nothing."""
        value, pid = row["payload"], row["id"]
        matches = [doc for doc in self.store.publications(value["knowledge_base_id"], pid)
                   if (doc.get("metadata") or {}).get("content_sha256") == value["content_sha256"]]
        if len(matches) == 1:
            self.journal.update(pid, knowledge_id=matches[0]["id"], upload_status="uploaded")
            return self.journal.get(pid)
        raise HTTPException(409, "upload outcome unknown; reconciliation found no unique fixed version; no resend performed")

    def publish(self, req):
        value = self.prepare(req)
        pid = publication_id(value)
        with self.write_lock:
            row = self.journal.get(pid)
            if row:
                prior = row["payload"]
                if value.get("is_demo", False) != prior.get("is_demo", False):
                    raise HTTPException(409, "fixed version simulation status cannot change")
                for k in ("raw_sha256", "content_sha256", "source_scope", "raw_locator"):
                    if value[k] != prior[k]:
                        raise HTTPException(409, "fixed version already exists with different identity/content/scope")
                if row["upload_status"] == "deleted":
                    raise HTTPException(409, "publication was withdrawn and its document deleted; publish a new version")
                if row["knowledge_id"] and row["upload_status"] == "accepted":
                    self.verify_accepted(pid)  # created upstream, not yet verified: verify, never upload
                    row = self.journal.get(pid)
                elif not row["knowledge_id"] and row["upload_status"] in ("rejected", "duplicate"):
                    # the upstream refused the earlier upload before creating anything: uploading again is safe
                    self.upload(pid, prior)
                    row = self.journal.get(pid)
                elif not row["knowledge_id"]:
                    row = self.recover(row)  # outcome unknown: never re-sent blindly, only found back
                self.ensure_binding(row)
                return self.published(pid)
            kb = self.request("GET", "/api/v1/knowledge-bases/" + value["knowledge_base_id"])["data"]
            model = self.check_model("embedding")
            if kb["embedding_model_id"] != model["id"]:
                raise HTTPException(409, "knowledge base embedding model differs from the pinned model")
            value["embedding_provenance"] = model_descriptor(model)
            value["chunking"] = kb["chunking_config"]
            value["indexed_text_sha256"] = value["content_sha256"]  # v2: the uploaded text is the content
            if not self.journal.reserve(pid, value):
                raise HTTPException(409, "publication is already being delivered")
            self.upload(pid, value)
            self.ensure_binding(self.journal.get(pid))
            return self.published(pid)

    def published(self, pid):
        """The receipt of a publish call: the status, and duplicate_content when WeKnora already holds these bytes
        in this knowledge base under another publication (nothing was created for this one)."""
        receipt = self.status(pid)
        if self.journal.get(pid)["upload_status"] == "duplicate":
            receipt["index_status"] = "duplicate_content"
        return receipt

    def upload(self, pid, value):
        """One physical upload of a reserved publication, recorded per attempt. Before the request the publication
        is durably sending with an in-flight attempt, so a process lost mid-request is reconciled, never re-sent.
        Only a response proving a refusal before creation makes it rejected (and re-uploadable)."""
        metadata = self.metadata(value, pid)
        self.journal.update(pid, upload_status="sending")
        attempt = self.journal.record_attempt(pid, "in_flight", None, "")
        try:
            result = self.request("POST", "/api/v1/knowledge-bases/" + value["knowledge_base_id"] + "/knowledge/file",
                files={"file": (file_name(value["title"]), value["content"].encode(), "text/markdown")},
                data={"metadata": json.dumps(metadata, ensure_ascii=False), "channel": "api",
                      "process_config": json.dumps({"summary_enabled": False, "graph_enabled": False,
                          "extract_config": {"enabled": False},
                          "question_generation_config": {"enabled": False, "question_count": 0},
                          "chunking_config": value["chunking"]})})
        except UpstreamError as exc:
            refused = exc.upstream_status in REFUSED_BEFORE_CREATION
            self.journal.finish_attempt(pid, attempt, "rejected" if refused else "unknown", exc.upstream_status, exc.reason)
            self.journal.update(pid, upload_status="rejected" if refused else "unknown")
            raise
        except HTTPException:
            self.journal.finish_attempt(pid, attempt, "unknown", None, "bridge_error")
            self.journal.update(pid, upload_status="unknown")
            raise
        doc = result.get("data") or result.get("knowledge")
        if not isinstance(doc, dict) or not doc.get("id"):
            self.journal.finish_attempt(pid, attempt, "unknown", None, "no_knowledge_id")
            self.journal.update(pid, upload_status="unknown")
            raise HTTPException(502, "upload returned no knowledge ID")
        # WeKnora accepted it: keep the ID before anything else can fail, so every later step only verifies
        self.journal.update(pid, knowledge_id=doc["id"], upload_status="accepted")
        self.journal.finish_attempt(pid, attempt, "uploaded", None, "knowledge_created")
        self.verify_accepted(pid)

    def verify_accepted(self, pid):
        """The accepted document must carry this fixed version (a 409 duplicate may point at another one)."""
        row = self.journal.get(pid)
        check = self.get_document(row["knowledge_id"])
        if (check.get("metadata") or {}).get("publication_id") != pid:
            # WeKnora answers an upload of bytes it already holds in this knowledge base with that other document
            # (there is no first line making every upload unique any more): this publication created nothing.
            # Not an error to retry: the receipt says duplicate_content; a later replay uploads again and is bound
            # if the other document is gone by then
            self.journal.update(pid, knowledge_id=None, upload_status="duplicate")
            return
        self.journal.update(pid, upload_status="uploaded")

    def ensure_binding(self, row):
        if not row["knowledge_id"]:
            return
        value = row["payload"]
        doc = self.get_document(row["knowledge_id"])
        expected = self.metadata(value, row["id"])
        if row["source_status"] != "active":
            expected["source_status"] = row["source_status"]
        meta = doc.get("metadata") or {}
        immutable_fields = (*IDENTITY_FIELDS, "source_scope", "raw_locator", "publication_id",
                            "content_sha256", "indexed_text_sha256", "contract_version",
                            *(k for k in ("artifact_key", "piece") if k in expected))
        if "is_demo" in value:
            immutable_fields += ("is_demo",)
        if any(meta.get(k) != expected[k] for k in immutable_fields):
            raise HTTPException(409, "upstream fixed source metadata mismatch")
        if row["source_status"] == "active":
            if meta.get("source_status") not in (None, "active"):
                raise HTTPException(409, "upstream source was explicitly disabled")
            # The native parser saves a Knowledge snapshot after indexing and
            # can overwrite a PUT made while parsing. Fabric replays a
            # publication whose binding is pending; finalize only after that
            # last native save.
            if doc["parse_status"] != "completed":
                return
        # The identity was stored atomically in metadata at upload (the official WeKnora API has no other
        # metadata field). What is left to set is the display title: the upload names the document by its file.
        if doc.get("title") != value["title"][:255]:
            self.request("PUT", "/api/v1/knowledge/" + row["knowledge_id"], json={"title": value["title"][:255]})

    def row(self, pid, receipt_only=False):
        row = self.journal.get(pid, with_attempt=True)
        if row is None:
            raise HTTPException(404, "publication not found")
        value = row["payload"]
        if not receipt_only:
            self.authorize(value["knowledge_base_id"], value["source_scope"], value, is_demo=value.get("is_demo", False))
        # Receipt/cleanup access is confined to bindings this authenticated
        # service previously registered. It reveals no document content and
        # remains available after a source mapping has been revoked.
        return row

    def inspect(self, row):
        """(document, chunks, reasons) - see inspect_with_upstream, which also returns the upstream document."""
        doc, chunks, reasons, _ = self.inspect_with_upstream(row)
        return doc, chunks, reasons

    def inspect_with_upstream(self, row):
        value = row["payload"]
        if not row["knowledge_id"]:
            return None, [], ["upload_not_confirmed"], None
        authorized_doc = None
        try:
            authorized_doc = self.get_document(row["knowledge_id"])
            if authorized_doc["knowledge_base_id"] != value["knowledge_base_id"]:
                return None, [], ["source_binding_mismatch"], None
            doc, chunks = self.store.document(value["knowledge_base_id"], row["knowledge_id"])
            if doc and doc["tenant_id"] != authorized_doc["tenant_id"]:
                return None, [], ["source_binding_mismatch"], None
        except HTTPException:
            return None, [], ["upstream_access_unavailable"], None
        except ValueError as exc:
            if "chunk limit" in str(exc):
                # more chunks than this service verifies: an explainable budget limit, not a passing outage
                return None, [], ["chunk_budget_exceeded"], authorized_doc
            return None, [], ["vector_store_unavailable"], authorized_doc
        except Exception:
            return None, [], ["vector_store_unavailable"], authorized_doc
        if doc is None:
            return None, [], ["upstream_document_missing"], None
        expected = self.metadata(value, row["id"])
        meta = doc.get("metadata") or {}
        reasons = []
        binding_fields = (*IDENTITY_FIELDS, "publication_id", "raw_locator", "source_scope", "content_sha256",
                          "indexed_text_sha256", *(k for k in ("artifact_key", "piece") if k in expected))
        if "is_demo" in value:
            binding_fields += ("is_demo",)
        if any(meta.get(k) != expected[k] for k in binding_fields):
            reasons.append("source_binding_mismatch")
        elif row["source_status"] == "active" and authorized_doc.get("title") != value["title"][:255]:
            reasons.append("display_title_pending")  # ensure_binding sets it once parsing has completed
        if len({c["id"] for c in chunks}) != len(chunks):
            reasons.append("duplicate_chunk_vectors")
        if meta.get("content_sha256") != value["content_sha256"] or meta.get("indexed_text_sha256") != value["indexed_text_sha256"]:
            reasons.append("index_text_mismatch")
        if doc["embedding_model_id"] != value["embedding_provenance"]["model_id"]:
            reasons.append("embedding_model_binding_changed")
        if (row["source_status"] != "active" or meta.get("source_status") not in (None, "active")
                or doc["enable_status"] != "enabled"):
            reasons.append("source_disabled")
        return doc, chunks, reasons, authorized_doc

    def status(self, pid):
        row = self.row(pid, receipt_only=True)
        if row["source_status"] != "active" and (row["upload_status"] == "deleted" or not row["knowledge_id"]):
            return self.removed(row)
        return self.live_status(row)

    def live_status(self, row):
        pid, value = row["id"], row["payload"]
        doc, chunks, reasons, upstream = self.inspect_with_upstream(row)
        text_chunks = [c for c in chunks if c["chunk_type"] == "text"]
        vectors = [c for c in text_chunks if c["is_enabled"] and c["vector_enabled"] and c["embedding"]]
        # the vector store could not be read: the parse status the upstream API confirmed stays (it is not
        # "unparsed"); nothing is ready without the vectors checked
        parse = doc["parse_status"] if doc else ((upstream or {}).get("parse_status") or "unknown")
        ready = bool(text_chunks) and len(vectors) == len(text_chunks) and parse in ("completed", "finalizing") and not reasons
        disabled = row["source_status"] != "active" or "source_disabled" in reasons
        confirmed_disabled = disabled and doc is not None and all(not c["is_enabled"] and not c["vector_enabled"] for c in chunks)
        vector_status = "ready" if ready else "pending"
        index_status = "ready" if ready else "pending"
        if "chunk_budget_exceeded" in reasons:
            vector_status = index_status = "budget_exceeded"
        elif {"vector_store_unavailable", "upstream_access_unavailable"}.intersection(reasons):
            vector_status = index_status = "unavailable"
        elif confirmed_disabled:
            vector_status = index_status = "disabled"
        elif parse in ("failed", "cancelled") and not disabled:
            index_status = "failed"
        elif parse == "completed" and not vectors and not disabled:
            vector_status = "missing"
        version = digest([row["knowledge_id"], value["indexed_text_sha256"], value["embedding_provenance"], value["chunking"],
                          [(c["id"],str(c["updated_at"]),str(c["vector_updated_at"]),c["is_enabled"],c["vector_enabled"]) for c in chunks]])
        return {"contract_version": CONTRACT, "is_demo": value.get("is_demo", False),
                "publication_id": pid, "knowledge_id": row["knowledge_id"],
                "knowledge_base_id": value["knowledge_base_id"], "identity": identity(value), "raw_locator": value["raw_locator"],
                "source_scope": value["source_scope"], "content_sha256": value["content_sha256"],
                "indexed_text_sha256": value["indexed_text_sha256"], "upload_status": row["upload_status"],
                # the latest physical upload attempt (append-only journal): which attempt this receipt speaks of
                "last_attempt": row.get("last_attempt"),
                "parse_status": parse, "vector_status": vector_status, "index_status": index_status,
                "binding_status": "bound" if doc and not UNBOUND.intersection(reasons) else "pending",
                "source_status": "disabled" if disabled else "active", "source_change_type": row["source_status"] if row["source_status"] != "active" or not disabled else "disabled_upstream",
                "disable_reason": row["disable_reason"], "display_title_truncated": len(value["title"]) > 255,
                "chunk_count": len(chunks), "vector_count": len(vectors),
                "index_version": version, "graph_status": "not_requested", "degraded_reasons": reasons}

    def feature(self, row, include_chunks=False):
        value = row["payload"]
        status = self.status(row["id"])
        doc, chunks, reasons = self.inspect(row)
        provenance = {**value["embedding_provenance"], "verified": False}
        text_chunks = [c for c in chunks if c["chunk_type"] == "text"]
        vectors = []
        if status["index_status"] != "ready":
            reasons.append("index_not_ready")
        try:
            current_model = self.store.model(doc["embedding_model_id"]) if doc else None
            configured_model = self.configured_model("embedding")
            if (not current_model
                    or model_configuration_fingerprint(current_model) != model_configuration_fingerprint(configured_model)
                    or model_descriptor(configured_model) != value["embedding_provenance"]):
                reasons.append("embedding_model_provenance_unverified")
            for chunk in text_chunks:
                if not chunk["embedding"] or not chunk["is_enabled"] or not chunk["vector_enabled"]:
                    reasons.append("incomplete_vector_coverage")
                    continue
                vec = json.loads(chunk["embedding"])
                if len(vec) != provenance["dimension"] or chunk["dimension"] != provenance["dimension"]:
                    reasons.append("embedding_dimension_mismatch")
                vectors.append(vec)
            embedding = aggregate(vectors) if not reasons else None
        except Exception:
            reasons.append("vector_read_or_aggregation_failed")
            embedding = None
        provenance["verified"] = embedding is not None
        result = {**status, "title": value["title"], "text": value["content"], "embedding": embedding,
                  "embedding_provenance": provenance, "chunking": value["chunking"], "aggregation": AGGREGATION,
                  "status": "ready" if embedding else "unavailable", "degraded_reasons": sorted(set(reasons))}
        if include_chunks:
            result["chunks"] = [{"chunk_id": c["id"], "knowledge_id": row["knowledge_id"], "identity": identity(value),
                "chunk_index": c["chunk_index"], "text": c["content"], "start_at": c["start_at"], "end_at": c["end_at"],
                "chunk_type": c["chunk_type"], "is_enabled": c["is_enabled"], "dimension": c["dimension"],
                "embedded_text_sha256": digest(c["embedded_text"].encode()) if c.get("embedded_text") is not None else None,
                "source_binding": "knowledge_foreign_key"} for c in chunks]
        return result

    def features(self, req):
        self.authorize(req.knowledge_base_id, req.source_scope, is_demo=req.is_demo)
        for member in req.members:
            self.authorize(req.knowledge_base_id, req.source_scope, member.model_dump(), is_demo=req.is_demo)
        features, excluded, seen = [], [], set()
        total_text_bytes, total_chunks = 0, 0
        for member in req.members:
            value = member.model_dump(exclude_none=True)
            pid = publication_id({**value, "knowledge_base_id": req.knowledge_base_id})
            if pid in seen:
                raise HTTPException(400, "duplicate fixed member")
            seen.add(pid)
            row = self.journal.get(pid)
            reason = None
            if row is None:
                reason = "fixed_version_not_published"
            elif row["payload"].get("is_demo", False) != req.is_demo:
                reason = "simulation_status_mismatch"
            elif identity(row["payload"]) != identity(value) or row["payload"]["source_scope"] != req.source_scope:
                reason = "fixed_version_identity_mismatch"
            elif member.knowledge_id and member.knowledge_id != row["knowledge_id"]:
                reason = "knowledge_id_mismatch"
            elif row["source_status"] != "active":
                reason = "source_disabled"
            if reason:
                excluded.append({"identity": identity(value), "reason": reason})
                continue
            self.row(pid)
            doc, inspected_chunks, reasons = self.inspect(row)
            if not doc or {"source_disabled", "source_binding_mismatch", "index_text_mismatch"}.intersection(reasons):
                excluded.append({"identity": identity(value), "reason": reasons[0] if reasons else "upstream_unavailable"})
                continue
            total_text_bytes += len(row["payload"]["content"].encode())
            total_chunks += len(inspected_chunks)
            if total_text_bytes > 10000000 or total_chunks > 10000:
                raise HTTPException(400, "batch exceeds 10 MB text or 10000 chunks; split the fixed member list")
            features.append(self.feature(row, req.include_chunks))
        members = sorted([identity(m.model_dump()) for m in req.members], key=lambda m: json.dumps(m,sort_keys=True))
        return {"contract_version": CONTRACT, "is_demo": req.is_demo,
                "scope_fingerprint": digest([req.knowledge_base_id, req.source_scope, members]),
                "requested_count": len(req.members), "returned_count": len(features), "features": features, "excluded": excluded,
                "population": "explicit_members_only", "statistical_unit": "document_version", "aggregation": AGGREGATION}

    def disable(self, pid, req):
        """Withdraw a publication: the WeKnora document is deleted through the official API (DELETE /knowledge/{id},
        which removes its chunks and embeddings); Fabric keeps the history. A publication WeKnora never held
        (duplicate or rejected upload) is only marked here. Repeating it is safe: an already deleted document
        is not deleted again, the receipt reports what is still left upstream until nothing is."""
        with self.write_lock:
            row = self.row(pid, receipt_only=True)
            if not row["knowledge_id"] and row["upload_status"] not in ("duplicate", "rejected"):
                row = self.recover(row)
            self.journal.update(pid, source_status=req.state, disable_reason=req.reason)
            if row["knowledge_id"] and row["upload_status"] != "deleted":
                self.delete_document(row["knowledge_id"])
                self.journal.update(pid, upload_status="deleted")
            return self.status(pid)

    def suspend(self, pid, req, enabled=False):
        """停用（enabled=False）或恢复（True）一篇已发布的知识，不删：经 WeKnora 正常的分块接口
        PUT /api/v1/chunks/{knowledge_id}/{chunk_id} {"is_enabled": ...} 把这篇的文本分块逐块关掉（或打开），
        WeKnora 自己同步向量索引、记分块修订；文档、分块、向量都留着，随时可恢复。回执库记 source_status=suspended
        （恢复后回 active）。已经是目标状态的分块不再改，重复调用安全。PDF 解析质量门 12-03 用它停用清库前送进去的 PDF 文章。"""
        with self.write_lock:
            row = self.row(pid, receipt_only=True)
            kid = row["knowledge_id"]
            if not kid or row["upload_status"] == "deleted":
                return {"publication_id": pid, "knowledge_id": kid, "changed": 0, "failed": [],
                        "note": "WeKnora 里没有这篇（没建成或已删除），不用停用"}
            value = row["payload"]
            _, chunks = self.store.document(value["knowledge_base_id"], kid)
            changed, failed = 0, []
            for chunk in chunks:
                if chunk["chunk_type"] != "text" or bool(chunk["is_enabled"]) == enabled:
                    continue
                try:
                    self.request("PUT", "/api/v1/chunks/" + quote(kid, safe="") + "/" + quote(chunk["id"], safe=""),
                                 json={"is_enabled": enabled})
                    changed += 1
                except (UpstreamError, HTTPException) as exc:
                    failed.append({"chunk_id": chunk["id"], "status": getattr(exc, "status_code", None)})
            if not failed:
                self.journal.update(pid, source_status="active" if enabled else "suspended",
                                    disable_reason=None if enabled else req.reason)
            _, after = self.store.document(value["knowledge_base_id"], kid)
            text_chunks = [c for c in after if c["chunk_type"] == "text"]
            return {"publication_id": pid, "knowledge_id": kid, "changed": changed, "failed": failed,
                    "text_chunks": len(text_chunks),
                    "enabled_chunks": sum(1 for c in text_chunks if c["is_enabled"]),
                    "vector_enabled_chunks": sum(1 for c in text_chunks if c.get("vector_enabled"))}

    def delete_document(self, kid):
        try:
            self.request("DELETE", "/api/v1/knowledge/" + quote(kid, safe=""))
        except UpstreamError as exc:
            if exc.upstream_status != 404:  # already gone upstream is what was asked for
                raise

    def removed(self, row):
        """Receipt of a withdrawn publication whose document was deleted (or never existed): disabled once
        WeKnora holds no live document, chunk or embedding for it (the deletion runs asynchronously upstream)."""
        value = row["payload"]
        left = {"knowledge": 0, "chunks": 0, "embeddings": 0}
        reasons = []
        if row["knowledge_id"]:
            try:
                left = self.store.remnants(value["knowledge_base_id"], row["knowledge_id"])
            except Exception:
                reasons.append("vector_store_unavailable")
        gone = not reasons and not any(left.values())
        if not gone and not reasons:
            reasons.append("deletion_pending")
        status = "disabled" if gone else ("unavailable" if reasons == ["vector_store_unavailable"] else "pending")
        return {"contract_version": CONTRACT, "is_demo": value.get("is_demo", False),
                "publication_id": row["id"], "knowledge_id": row["knowledge_id"],
                "knowledge_base_id": value["knowledge_base_id"], "identity": identity(value), "raw_locator": value["raw_locator"],
                "source_scope": value["source_scope"], "content_sha256": value["content_sha256"],
                "indexed_text_sha256": value["indexed_text_sha256"], "upload_status": row["upload_status"],
                "last_attempt": row.get("last_attempt"),
                "parse_status": "deleted" if row["knowledge_id"] else "not_created",
                "vector_status": status, "index_status": status, "binding_status": "pending",
                "source_status": "disabled", "source_change_type": row["source_status"],
                "disable_reason": row["disable_reason"], "display_title_truncated": len(value["title"]) > 255,
                "chunk_count": left["chunks"], "vector_count": left["embeddings"],
                "index_version": digest([row["knowledge_id"], value["indexed_text_sha256"], "removed", left]),
                "graph_status": "not_requested", "degraded_reasons": reasons}

    def model_call(self, kind, payload):
        model = self.check_model(kind)
        params = model["parameters"]
        if params.get("provider") not in ("generic", "openai", ""):
            raise HTTPException(503, "model provider protocol is unsupported by this bounded extension")
        endpoint = params["base_url"].rstrip("/") + ("/embeddings" if kind == "embedding" else "/rerank")
        headers = {"Content-Type": "application/json"}
        if params.get("api_key"):
            headers["Authorization"] = "Bearer " + params["api_key"]
        try:
            response = self.client.post(endpoint, json={"model": model["name"], **payload}, headers=headers)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, kind + " model request failed") from None
        return result, model_descriptor(model)

    def _searchable(self, kid, req, cache):
        """The publication behind a hit, or why it is not returned (counted, never shown): not registered by this
        service, disabled, another scope or simulation status, or outside the current source mapping."""
        if kid not in cache:
            row = self.journal.by_knowledge(kid)
            if row is None:
                cache[kid] = "not_registered"
            elif row["source_status"] != "active":
                cache[kid] = "disabled"
            else:
                value = row["payload"]
                if (value["knowledge_base_id"], value.get("is_demo", False)) != (req.knowledge_base_id, req.is_demo)                         or value["source_scope"] not in req.source_scopes:
                    cache[kid] = "other_scope"
                else:
                    try:
                        self.authorize(req.knowledge_base_id, value["source_scope"], value, is_demo=req.is_demo)
                        cache[kid] = row
                    except HTTPException:
                        cache[kid] = "not_authorized"
        return cache[kid]

    def search(self, req):
        """Candidate recall over the whole knowledge base: one keyword and one vector hybrid-search call without a
        knowledge-id list, reciprocal rank fusion, and only hits bound to an active publication of this service in
        an authorized scope (the others are counted by reason, never shown). The cost follows the hits, not the
        number of publications. This is recall only: the caller (Fabric) verifies the candidates first and
        reranks the verified ones through /rerank, so no model reads text that has not been checked; there is
        no reranking here to bypass that order. One call covers every requested scope of this knowledge base."""
        for scope in req.source_scopes:
            self.authorize(req.knowledge_base_id, scope, is_demo=req.is_demo)
        execution = {"keyword": "not_run", "vector": "not_run", "embedding": "not_run", "degraded_reasons": [],
                     "search_scope": "knowledge_base"}
        query_embedding = None
        try:
            embedded, descriptor = self.model_call("embedding", {"input": [req.query_text]})
            query_embedding = embedded["data"][0]["embedding"]
            if len(query_embedding) != descriptor["dimension"] or any(not math.isfinite(x) for x in query_embedding):
                raise ValueError("bad embedding")
            execution.update(embedding="succeeded", embedding_model=descriptor,
                             embedding_usage=embedded.get("usage"), embedding_usage_status="reported" if embedded.get("usage") else "unknown")
        except (HTTPException, KeyError, IndexError, ValueError, TypeError) as exc:
            execution["embedding"] = "failed"
            if isinstance(exc, HTTPException) and exc.status_code == 409:
                execution["embedding_error_code"] = "model_configuration_changed"
            execution["degraded_reasons"].append("query_embedding_failed")
        merged, cache, filtered = {}, {}, {}
        for mode in ("keyword", "vector"):
            if mode == "vector" and query_embedding is None:
                execution[mode] = "skipped"
                continue
            body = {"query_text": req.query_text, "match_count": min(MAX_CANDIDATES, req.top_k * 3),
                    "disable_vector_match": mode == "keyword", "disable_keywords_match": mode == "vector",
                    "vector_threshold": 0, "keyword_threshold": 0, "skip_context_enrichment": True}
            if mode == "vector":
                body["query_embedding"] = query_embedding
            try:
                data = self.request("GET", "/api/v1/knowledge-bases/" + req.knowledge_base_id + "/hybrid-search", json=body)["data"] or []
            except HTTPException:
                execution[mode] = "failed"
                execution["degraded_reasons"].append(mode + "_retrieval_failed")
                continue
            execution[mode] = "succeeded"
            execution[mode + "_result_count"] = len(data)
            rank = 0
            for hit in data:
                cid, kid = hit.get("id") or hit.get("chunk_id"), hit.get("knowledge_id")
                if not cid or not kid:
                    continue
                row = self._searchable(kid, req, cache)
                if isinstance(row, str):
                    filtered[row] = filtered.get(row, 0) + 1
                    continue
                if cid not in merged:
                    merged[cid] = {**hit, "chunk_id": cid, "score": 0.0, "retrieval_modes": [], "_row": row}
                merged[cid]["score"] += 1.0 / (60 + rank + 1)
                rank += 1
                if mode not in merged[cid]["retrieval_modes"]:
                    merged[cid]["retrieval_modes"].append(mode)
        if execution["keyword"] == "failed" and execution["vector"] in ("failed", "skipped"):
            raise HTTPException(502, "all retrieval channels failed")
        hits = sorted(merged.values(), key=lambda x: (-x["score"], x["chunk_id"]))
        results = []
        for hit in hits[:req.top_k]:
            row = hit.pop("_row")
            value = row["payload"]
            results.append({**hit, "is_demo": value.get("is_demo", False), "publication_id": row["id"], "identity": identity(value),
                            "raw_locator": value["raw_locator"], "source_scope": value["source_scope"],
                            "content_sha256": value["content_sha256"], "metadata": value.get("metadata")})
        for hit in hits[req.top_k:]:
            hit.pop("_row", None)
        execution["degraded_reasons"] = sorted(set(execution["degraded_reasons"]))
        execution.update(degraded=bool(execution["degraded_reasons"]), filtered_counts=filtered,
                         candidate_count=len(hits), fusion="reciprocal_rank_fusion_k60",
                         upstream_source_commit=self.cfg.get("upstream_source_commit"),
                         upstream_image=self.cfg.get("upstream_image"))
        return {"contract_version": CONTRACT, "is_demo": req.is_demo, "results": results, "execution": execution}

    @staticmethod
    def _rerank_scores(result, count):
        scores = result.get("results") or result.get("data")
        if len(scores) != count or {s["index"] for s in scores} != set(range(count)):
            raise ValueError("incomplete rerank scores")
        out = {}
        for item in scores:
            score = float(item["relevance_score"])
            if not math.isfinite(score):
                raise ValueError("bad rerank score")
            out[item["index"]] = score
        return out

    def rerank(self, req):
        """Rerank texts the caller already verified, with the pinned rerank model; reports model and usage."""
        self.authorize(req.knowledge_base_id, req.source_scope, is_demo=req.is_demo)
        result, descriptor = self.model_call("rerank", {"query": req.query_text, "documents": req.documents,
                                                        "top_n": len(req.documents)})
        try:
            scores = self._rerank_scores(result, len(req.documents))
        except (KeyError, TypeError, ValueError):
            raise HTTPException(502, "rerank model returned incomplete scores") from None
        return {"contract_version": CONTRACT, "is_demo": req.is_demo,
                "scores": [{"index": i, "relevance_score": scores[i]} for i in range(len(req.documents))],
                "rerank_model": descriptor, "usage": result.get("usage"),
                "usage_status": "reported" if result.get("usage") else "unknown"}
