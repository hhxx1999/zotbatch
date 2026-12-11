"""Tests for G2 (search, strict dedup, OA waterfall, Option A paywall) and G3 (PDF Hook security)."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from zotbatch.discovery import (
    NEEDS_PDF_TAG,
    CandidatePaper,
    PdfHookSecurityError,
    build_fetch_plan,
    deduplicate_candidates,
    search_literature,
    validate_and_run_pdf_hook,
)
from zotbatch.importers.bibtex import BibtexImporter
from zotbatch.importers.bridge import BridgeImporter
from zotbatch.importers.connector import ConnectorImporter
from zotbatch.models import MetadataRecord
from zotbatch.zotero_local import ExistingLibraryIndex


def test_g2_strict_dedup_counterexample_never_merges_title_similar_without_id() -> None:
    """G2 must-fail counterexample: preprint vs published with identical title & distinct/no shared ID."""
    preprint = CandidatePaper(
        metadata=MetadataRecord(
            title="Attention Is All You Need",
            item_type="preprint",
            year="2017",
            arxiv_id="1706.03762",
            source="arxiv",
            confidence=0.94,
        ),
        oa_status="open_access",
        oa_pdf_url="https://arxiv.org/pdf/1706.03762.pdf",
    )
    journal_ver = CandidatePaper(
        metadata=MetadataRecord(
            title="Attention Is All You Need",
            item_type="conferencePaper",
            year="2017",
            doi="10.5555/3295222.3295349",
            source="crossref",
            confidence=0.92,
        ),
        oa_status="closed_or_unknown",
    )

    deduped = deduplicate_candidates([preprint, journal_ver])
    # MUST keep both — NEVER auto-merge on title similarity!
    assert len(deduped) == 2
    assert all(c.possible_duplicate is True for c in deduped)


def test_g2_search_exact_doi_dedup_oa_download_and_option_a_paywall(tmp_path: Path) -> None:
    fake_pdf = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"

    def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes]:
        if "api.openalex.org/works?" in url:
            return 200, json.dumps(
                {
                    "results": [
                        {
                            "title": "Open Catalyst Benchmark",
                            "publication_year": 2024,
                            "doi": "https://doi.org/10.1000/oa-paper",
                            "cited_by_count": 50,
                            "open_access": {"is_oa": True},
                            "best_oa_location": {"pdf_url": "https://oa.example.org/paper.pdf"},
                            "authorships": [{"author": {"display_name": "Jane Doe"}}],
                        },
                        {
                            "title": "Paywalled Electrochemistry Review",
                            "publication_year": 2024,
                            "doi": "https://doi.org/10.1000/paywall-paper",
                            "cited_by_count": 20,
                            "open_access": {"is_oa": False},
                            "authorships": [{"author": {"display_name": "Bob Lee"}}],
                        },
                    ]
                }
            ).encode("utf-8")
        if "api.crossref.org/works?" in url:
            # Duplicate exact DOI of Open Catalyst Benchmark -> MUST merge on exact DOI
            return 200, json.dumps(
                {
                    "message": {
                        "items": [
                            {
                                "title": ["Open Catalyst Benchmark"],
                                "DOI": "10.1000/oa-paper",
                                "published-print": {"date-parts": [[2024]]},
                            }
                        ]
                    }
                }
            ).encode("utf-8")
        if url == "https://oa.example.org/paper.pdf":
            return 200, fake_pdf
        return 404, b""

    cands = search_literature("catalyst", sources=("openalex", "crossref"), http_get=fake_get)
    assert len(cands) == 2

    # Existing library already has nothing; run fetch plan with download_pdfs=True
    lib = ExistingLibraryIndex(reachable=True, dois={"10.1000/already-there": "ZEXIST"})
    plan, audit = build_fetch_plan(
        cands,
        download_dir=tmp_path / "dl",
        library_index=lib,
        download_pdfs=True,
        http_get=fake_get,
    )
    assert audit["oa_downloaded"] == 1
    assert audit["paywall_tagged"] == 1

    by_doi = {item.metadata.doi: item for item in plan.items}
    oa_item = by_doi["10.1000/oa-paper"]
    pw_item = by_doi["10.1000/paywall-paper"]
    assert oa_item.file_path != ""
    assert Path(oa_item.file_path).is_file()
    assert pw_item.file_path == ""
    assert NEEDS_PDF_TAG in pw_item.metadata.tags

    # Option A verification across backends:
    # 1. Connector saves metadata-only paywalled item without calling /connector/saveAttachment
    saved_items: list[dict] = []
    saved_atts: list[int] = []

    class MockConn(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            if self.path == "/connector/saveItems":
                saved_items.append(json.loads(raw.decode("utf-8")))
            elif self.path == "/connector/saveAttachment":
                saved_atts.append(len(raw))
            self.send_response(201)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), MockConn)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        rep_conn = ConnectorImporter(base_url=f"http://127.0.0.1:{port}").run(plan, dry_run=False)
        assert rep_conn.summary()["created"] == 2
        assert len(saved_items) == 2
        assert len(saved_atts) == 1  # Only the OA item uploaded a PDF attachment!
    finally:
        server.shutdown()

    # 2. BibTeX exports both items cleanly with zotbatch:needs-pdf tag on paywall item
    rep_bib = BibtexImporter(output_dir=tmp_path / "bib").run(plan, dry_run=False)
    assert rep_bib.summary()["created"] == 2
    bib_text = Path(rep_bib.artifacts["bibtex"]).read_text(encoding="utf-8")
    assert NEEDS_PDF_TAG in bib_text

    # 3. Bridge M1 cleanly defers paywall no-PDF item without inventing a new endpoint
    bridge = BridgeImporter(base_url="http://127.0.0.1:1", token="tok")
    res_pw = bridge.import_item(pw_item, batch_tag="zotbatch:batch-test")
    assert res_pw.status == "skipped"
    assert "deferred_no_pdf" in res_pw.reason


def test_g3_pdf_hook_security_positive_and_counterexamples(tmp_path: Path) -> None:
    helper = tmp_path / "make_pdf.py"
    helper.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_bytes(b'%PDF-1.4\\n%%EOF')\n",
        encoding="utf-8",
    )
    out_pdf = tmp_path / "hooked.pdf"
    py_exe = Path(sys.executable)
    cmd_template = f'"{py_exe}" "{helper}" "{{output}}"'

    # Counterexample 1: allow_pdf_hook=False MUST raise PdfHookSecurityError
    with pytest.raises(PdfHookSecurityError, match="disabled by default"):
        validate_and_run_pdf_hook(
            hook_cmd_template=cmd_template,
            allow_pdf_hook=False,
            allowlist={py_exe.name},
            doi="10.1000/pw",
            title="Test",
            output_pdf_path=out_pdf,
        )

    # Counterexample 2: executable NOT in allowlist MUST raise PdfHookSecurityError
    with pytest.raises(PdfHookSecurityError, match="not in ZOTBATCH_PDF_HOOK_ALLOWLIST"):
        validate_and_run_pdf_hook(
            hook_cmd_template=cmd_template,
            allow_pdf_hook=True,
            allowlist={"curl.exe"},
            doi="10.1000/pw",
            title="Test",
            output_pdf_path=out_pdf,
        )

    # Positive: explicit opt-in + allowlisted executable succeeds & produces audit log
    audit = validate_and_run_pdf_hook(
        hook_cmd_template=cmd_template,
        allow_pdf_hook=True,
        allowlist={py_exe.name},
        doi="10.1000/pw",
        title="Test",
        output_pdf_path=out_pdf,
    )
    assert audit["returncode"] == 0
    assert audit["pdf_created"] is True
    assert out_pdf.is_file()
