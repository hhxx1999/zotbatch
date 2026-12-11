"""Integration tests for Bridge, Connector, and BibTeX importers using local HTTP mocks."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from zotbatch.importers.bibtex import BibtexImporter
from zotbatch.importers.bridge import BridgeImporter
from zotbatch.importers.connector import ConnectorImporter
from zotbatch.planner import build_import_plan
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.scanner import scan_directory


def test_recognize_flag_requires_connector_backend() -> None:
    from types import SimpleNamespace

    from zotbatch.cli import _make_importer

    args = SimpleNamespace(backend="bridge", recognize=True)
    with pytest.raises(ValueError, match="connector"):
        _make_importer(args, Path("."))


def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_bridge_importer_stored_linked_resume_and_rollback(sample_pdf_corpus: Path, tmp_path: Path) -> None:
    expected_token = "secret-test-token-123"
    received_imports: list[dict] = []
    rollback_calls: list[dict] = []

    class MockBridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, {"ok": True, "plugin": "zotbatch-bridge", "version": "0.1.0"})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                self._send(401, {"error": "Unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/items/import":
                received_imports.append(body)
                idx = len(received_imports)
                self._send(201, {"ok": True, "itemKey": f"ITEM{idx:04d}", "attachmentKey": f"ATT{idx:04d}"})
                return
            if self.path == "/v1/batches/rollback":
                rollback_calls.append(body)
                self._send(200, {"ok": True, "matchedCount": len(received_imports), "trashedCount": len(received_imports)})
                return
            self._send(404, {"error": "not found"})

    server, url = _start_server(MockBridgeHandler)
    try:
        records = scan_directory(sample_pdf_corpus, root_collection="Lab")
        resolved = MetadataResolver(ResolverConfig(offline=True)).resolve_batch(records)
        plan = build_import_plan(resolved, root_dir=str(sample_pdf_corpus), attachment_mode="linked", batch_id="b999")

        # 1. Wrong token fails auth cleanly on item import
        bad_bridge = BridgeImporter(base_url=url, token="wrong-token")
        bad_report = bad_bridge.run(plan, dry_run=False)
        assert bad_report.summary()["failed"] >= 1

        # 2. Valid token succeeds for actionable items (Attention + Chinese thesis) in linked mode
        ckpt = tmp_path / "ckpt.jsonl"
        bridge = BridgeImporter(base_url=url, token=expected_token)
        report = bridge.run(plan, dry_run=False, checkpoint_path=ckpt, resume=False)
        assert report.summary()["created"] == 2
        assert report.summary()["skipped"] == 1  # duplicate Attention PDF
        assert report.summary()["needs_review"] == 1  # scanned PDF
        assert all(req["attachmentMode"] == "linked" for req in received_imports)
        assert any(req["collectionPath"] == ["Lab", "AI", "Transformers"] for req in received_imports)

        # 3. Resume run does not re-import already created items
        before_count = len(received_imports)
        report_resumed = bridge.run(plan, dry_run=False, checkpoint_path=ckpt, resume=True)
        assert report_resumed.summary()["created"] == 2
        assert len(received_imports) == before_count

        # 4. Rollback invokes /v1/batches/rollback with exact batch tag
        rb = bridge.rollback_batch("b999", dry_run=False)
        assert rb["ok"] is True
        assert rollback_calls[-1]["batchTag"] == "zotbatch:batch-b999"
    finally:
        server.shutdown()


def test_connector_importer_and_linked_guard(sample_pdf_corpus: Path) -> None:
    saved_items: list[dict] = []
    saved_attachments: list[tuple[dict, int]] = []

    class MockConnectorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/connector/ping":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Zotero is running")
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/connector/saveItems":
                saved_items.append(json.loads(raw.decode("utf-8")))
                self.send_response(201)
                self.end_headers()
                return
            if self.path == "/connector/saveAttachment":
                meta = json.loads(self.headers.get("X-Metadata", "{}"))
                saved_attachments.append((meta, len(raw)))
                self.send_response(201)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server, url = _start_server(MockConnectorHandler)
    try:
        records = scan_directory(sample_pdf_corpus)
        resolved = MetadataResolver(ResolverConfig(offline=True)).resolve_batch(records)

        # Linked mode must be rejected by Connector preflight
        linked_plan = build_import_plan(resolved, attachment_mode="linked")
        with pytest.raises(ValueError, match="linked"):
            ConnectorImporter(base_url=url).run(linked_plan, dry_run=False)

        # Stored mode imports both items + raw PDF binaries
        stored_plan = build_import_plan(resolved, attachment_mode="stored")
        report = ConnectorImporter(base_url=url).run(stored_plan, dry_run=False)
        assert report.summary()["created"] == 2
        assert len(saved_items) == 2
        assert len(saved_attachments) == 2
        assert all(byte_len > 100 for _, byte_len in saved_attachments)
    finally:
        server.shutdown()


def test_bibtex_importer_writes_valid_bundle(sample_pdf_corpus: Path, tmp_path: Path) -> None:
    records = scan_directory(sample_pdf_corpus, root_collection="Refs")
    resolved = MetadataResolver(ResolverConfig(offline=True)).resolve_batch(records)
    plan = build_import_plan(resolved, attachment_mode="linked", batch_id="bib01")

    out_dir = tmp_path / "out"
    report = BibtexImporter(output_dir=out_dir).run(plan, dry_run=False)
    assert report.summary()["created"] == 2

    bib_path = Path(report.artifacts["bibtex"])
    manifest_path = Path(report.artifacts["manifest"])
    assert bib_path.is_file()
    assert manifest_path.is_file()

    bib_text = bib_path.read_text(encoding="utf-8")
    assert "application/pdf" in bib_text
    assert "zotbatch:batch-bib01" in bib_text
    assert "Attention Is All You Need" in bib_text


def test_connector_recognize_mode_success_and_failure(sample_pdf_corpus: Path) -> None:
    standalone_calls: list[tuple[dict, int]] = []
    recognized_calls: list[dict] = []
    saved_items: list[dict] = []
    saved_attachments: list[tuple[dict, int]] = []
    behavior = {"standalone": "ok", "recognize": "ok"}

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _json(self, code: int, obj: dict | None) -> None:
            raw = b"" if obj is None else json.dumps(obj).encode("utf-8")
            self.send_response(code)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/connector/ping":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Zotero is running")
                return
            if self.path.startswith("/api/users/0/items?q="):
                self._json(200, [])
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/connector/saveStandaloneAttachment":
                mode = behavior["standalone"]
                if mode == "missing404":
                    self._json(404, {"error": "not found"})
                    return
                if mode == "missing501":
                    self._json(501, {"error": "not implemented"})
                    return
                if mode == "error":
                    self._json(500, {"error": "boom"})
                    return
                standalone_calls.append((json.loads(self.headers.get("X-Metadata", "{}")), len(raw)))
                if mode == "lost":
                    # PDF recorded by the server, but the response never arrives.
                    self.close_connection = True
                    return
                if mode == "odd202":
                    self._json(202, {"queued": True})
                    return
                self._json(201, {"canRecognize": True})
                return
            if self.path == "/connector/getRecognizedItem":
                recognized_calls.append(json.loads(raw.decode("utf-8")))
                if behavior["recognize"] == "ok":
                    self._json(200, {"title": "Recognized", "itemType": "journalArticle"})
                else:
                    self._json(204, None)
                return
            if self.path == "/connector/saveItems":
                saved_items.append(json.loads(raw.decode("utf-8")))
                self.send_response(201)
                self.end_headers()
                return
            if self.path == "/connector/saveAttachment":
                saved_attachments.append((json.loads(self.headers.get("X-Metadata", "{}")), len(raw)))
                self.send_response(201)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server, url = _start_server(MockHandler)
    try:
        records = scan_directory(sample_pdf_corpus)
        resolved = MetadataResolver(ResolverConfig(offline=True)).resolve_batch(records)
        plan = build_import_plan(resolved, attachment_mode="stored")

        # 1. Recognition succeeds: Zotero creates the parent items, so the legacy
        #    saveItems + saveAttachment flow must not run at all.
        report = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report.summary()["created"] == 2
        assert len(standalone_calls) == 2
        assert len(recognized_calls) == 2
        assert all(meta["sessionID"] for meta, _ in standalone_calls)
        assert saved_items == []
        assert saved_attachments == []

        # 2. Recognition returns 204: the standalone PDF is kept, the row becomes
        #    needs_review, and we must NOT upload the same PDF again.
        behavior["recognize"] = "none"
        before_standalone = len(standalone_calls)
        report2 = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report2.summary()["created"] == 0
        assert report2.summary()["needs_review"] == 3
        assert len(standalone_calls) == before_standalone + 2
        assert saved_items == []
        assert saved_attachments == []

        # 3. Endpoint genuinely missing (404): nothing was stored, so the legacy
        #    parent + child import is the safe fallback.
        behavior["standalone"] = "missing404"
        before_saved = (len(saved_items), len(saved_attachments))
        report3 = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report3.summary()["created"] == 2
        assert (len(saved_items), len(saved_attachments)) == (before_saved[0] + 2, before_saved[1] + 2)

        # 3b. 501 ("not implemented") is the same class of answer as 404: safe to fall back.
        behavior["standalone"] = "missing501"
        before_saved = (len(saved_items), len(saved_attachments))
        report3b = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report3b.summary()["created"] == 2
        assert (len(saved_items), len(saved_attachments)) == (before_saved[0] + 2, before_saved[1] + 2)

        # 4. Upload lands but the response is lost (timeout / connection reset):
        #    the row must become needs_review WITHOUT re-uploading the PDF (superagent B1).
        behavior["standalone"] = "lost"
        before_standalone = len(standalone_calls)
        before_saved = (len(saved_items), len(saved_attachments))
        report4 = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report4.summary()["created"] == 0
        assert report4.summary()["needs_review"] == 3
        assert len(standalone_calls) == before_standalone + 2
        assert (len(saved_items), len(saved_attachments)) == before_saved

        # 5. 5xx: outcome unknown too, so no legacy re-upload.
        behavior["standalone"] = "error"
        before_standalone = len(standalone_calls)
        before_saved = (len(saved_items), len(saved_attachments))
        report5 = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report5.summary()["created"] == 0
        assert report5.summary()["needs_review"] == 3
        assert len(standalone_calls) == before_standalone
        assert (len(saved_items), len(saved_attachments)) == before_saved

        # 6. 2xx but not 200/201 (202 Accepted): outcome unknown, no legacy re-upload.
        behavior["standalone"] = "odd202"
        before_standalone = len(standalone_calls)
        before_saved = (len(saved_items), len(saved_attachments))
        report6 = ConnectorImporter(base_url=url, recognize=True).run(plan, dry_run=False)
        assert report6.summary()["created"] == 0
        assert report6.summary()["needs_review"] == 3
        assert len(standalone_calls) == before_standalone + 2
        assert (len(saved_items), len(saved_attachments)) == before_saved
    finally:
        server.shutdown()
