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
