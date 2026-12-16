"""Tests for G1 (read-only Zotero library, health, timeout/retry/structured errors, progressive annotations)
and G6 (organize read-only boundary).
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from zotbatch.cli import main
from zotbatch.mcp_server import handle_rpc_message
from zotbatch.organizer import OrganizeProposal, build_organize_plan
from zotbatch.zotero_local import (
    DEFAULT_LOCAL_TIMEOUT,
    DEFAULT_PAGE_LIMIT,
    ZoteroLocalAPIError,
    ZoteroLocalClient,
    compute_library_health,
    resolve_local_timeout,
)


def _sample_zotero_payloads() -> tuple[list[dict], list[dict], list[dict], dict[str, list[dict]]]:
    collections = [
        {"key": "COLROOT", "data": {"key": "COLROOT", "name": "Research", "parentCollection": False}},
        {"key": "COLAI", "data": {"key": "COLAI", "name": "AI", "parentCollection": "COLROOT"}},
        {"key": "COLEMPTY", "data": {"key": "COLEMPTY", "name": "EmptyBucket", "parentCollection": False}},
    ]
    top_items = [
        {
            "key": "PAPER001",
            "version": 12,
            "data": {
                "key": "PAPER001",
                "itemType": "journalArticle",
                "title": "Deep Reinforcement Learning for Electrocatalysis",
                "creators": [{"creatorType": "author", "firstName": "Alice", "lastName": "Smith"}],
                "date": "2024",
                "publicationTitle": "Nature Energy",
                "DOI": "10.1038/test-001",
                "abstractNote": "电催化与深度强化学习结合研究。",
                "collections": ["COLAI"],
                "tags": [{"tag": "topic:rl"}, {"tag": "unique-tag-1"}],
            },
        },
        {
            "key": "PAPER002",
            "version": 5,
            "data": {
                "key": "PAPER002",
                "itemType": "preprint",
                "title": "Deep Reinforcement Learning for Electrocatalysis",
                "creators": [{"creatorType": "author", "firstName": "Alice", "lastName": "Smith"}],
                "date": "2023",
                "extra": "arXiv: 2309.00001",
                "collections": [],
                "tags": [{"tag": "zotbatch:needs-pdf"}],
            },
        },
    ]
    attachments = [
        {
            "key": "ATT001",
            "version": 12,
            "data": {
                "key": "ATT001",
                "itemType": "attachment",
                "parentItem": "PAPER001",
                "title": "smith2024.pdf",
                "filename": "smith2024.pdf",
                "contentType": "application/pdf",
            },
        }
    ]
    children_by_att = {
        "ATT001": [
            {
                "key": "ANN001",
                "version": 12,
                "data": {
                    "key": "ANN001",
                    "itemType": "annotation",
                    "parentItem": "ATT001",
                    "annotationType": "highlight",
                    "annotationText": "Overpotential reduced by 42 mV under pulsed control.",
                    "annotationComment": "关键定量结论",
                    "annotationPageLabel": "4",
                },
            }
        ]
    }
    return collections, top_items, attachments, children_by_att


def _make_fake_get(
    collections: list[dict],
    top_items: list[dict],
    attachments: list[dict],
    children_by_att: dict[str, list[dict]],
    *,
    fail_items: bool = False,
    seen_urls: list[str] | None = None,
):
    def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes]:
        if seen_urls is not None:
            seen_urls.append(url)
        if "/collections" in url:
            return 200, json.dumps(collections).encode("utf-8")
        if "/children" in url:
            for att_key, kids in children_by_att.items():
                if f"/items/{att_key}/children" in url:
                    return 200, json.dumps(kids).encode("utf-8")
            return 200, b"[]"
        if "/items/top" in url:
            if fail_items:
                return 500, b"internal server error"
            return 200, json.dumps(top_items).encode("utf-8")
        if "itemType=attachment" in url:
            return 200, json.dumps(attachments).encode("utf-8")
        if "/items" in url:
            if fail_items:
                return 500, b"internal server error"
            return 200, json.dumps([*top_items, *attachments]).encode("utf-8")
        return 404, b"{}"

    return fake_get


def test_g1_defaults_timeout_env_and_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DEFAULT_LOCAL_TIMEOUT == 30.0
    assert DEFAULT_PAGE_LIMIT == 50

    monkeypatch.delenv("ZOTBATCH_ZOTERO_TIMEOUT", raising=False)
    assert resolve_local_timeout() == 30.0
    assert resolve_local_timeout(12.5) == 12.5

    monkeypatch.setenv("ZOTBATCH_ZOTERO_TIMEOUT", "45")
    assert resolve_local_timeout() == 45.0
    assert resolve_local_timeout(10.0) == 10.0


def test_g1_health_skips_annotations_while_kb_sync_fetches_on_demand() -> None:
    cols, top_items, atts, kids = _sample_zotero_payloads()

    # 1. library health (include_annotations=False): ZERO /children or annotation calls
    urls_health: list[str] = []
    client_h = ZoteroLocalClient(
        http_get=_make_fake_get(cols, top_items, atts, kids, seen_urls=urls_health),
        sleep_fn=lambda _: None,
    )
    snap_h = client_h.fetch_library_snapshot(include_annotations=False)
    assert snap_h.annotations_loaded is False
    assert all("/children" not in u and "annotation" not in u for u in urls_health)
    assert all("limit=50" in u for u in urls_health)

    p1_h = next(i for i in snap_h.items if i.key == "PAPER001")
    assert p1_h.has_pdf is True
    assert p1_h.annotations == []

    health = compute_library_health(snap_h)
    assert health["read_only"] is True
    assert health["annotations_loaded"] is False
    assert health["summary"]["uncollected_count"] == 1
    assert health["summary"]["empty_collection_count"] == 1
    assert health["summary"]["possible_duplicate_groups"] == 1
    assert health["summary"]["missing_pdf_count"] == 1

    # 2. kb sync (include_annotations=True): fetches annotations on demand per PDF attachment
    urls_kb: list[str] = []
    client_kb = ZoteroLocalClient(
        http_get=_make_fake_get(cols, top_items, atts, kids, seen_urls=urls_kb),
        sleep_fn=lambda _: None,
    )
    snap_kb = client_kb.fetch_library_snapshot(include_annotations=True)
    assert snap_kb.annotations_loaded is True
    assert any("/items/ATT001/children" in u for u in urls_kb)
    p1_kb = next(i for i in snap_kb.items if i.key == "PAPER001")
    assert len(p1_kb.annotations) == 1
    assert "42 mV" in p1_kb.annotations[0].text
    assert p1_kb.annotations[0].comment == "关键定量结论"


def test_g1_retry_once_recovers_from_transient_timeout() -> None:
    cols, top_items, atts, kids = _sample_zotero_payloads()
    base_get = _make_fake_get(cols, top_items, atts, kids)
    call_count = {"top": 0}
    sleeps: list[float] = []

    def flaky_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        if "/items/top" in url:
            call_count["top"] += 1
            if call_count["top"] == 1:
                raise TimeoutError("simulated transient timeout")
        return base_get(url, headers, timeout)

    client = ZoteroLocalClient(retries=1, retry_backoff=0.25, http_get=flaky_get, sleep_fn=sleeps.append)
    snap = client.fetch_library_snapshot(include_annotations=False)
    assert snap.reachable is True
    assert len(snap.items) == 2
    assert call_count["top"] == 2
    assert sleeps == [0.25]


def test_g1_counterexample_malformed_and_truncated_responses() -> None:
    cols, top_items, atts, kids = _sample_zotero_payloads()

    # Counterexample 1: HTTP 500 exhausts retry and raises structured ZoteroLocalAPIError
    bad_client = ZoteroLocalClient(
        http_get=_make_fake_get(cols, top_items, atts, kids, fail_items=True),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(ZoteroLocalAPIError) as exc_info:
        bad_client.fetch_library_snapshot()
    diag = exc_info.value.to_dict()
    assert diag["status_code"] == 500
    assert diag["attempts"] == 2
    assert "/items/top" in diag["url"]
    assert diag["timeout"] == 30.0

    # Counterexample 2: Truncation cap sets truncated=True and warning
    trunc_client = ZoteroLocalClient(http_get=_make_fake_get(cols, top_items, atts, kids), sleep_fn=lambda _: None)
    snap = trunc_client.fetch_library_snapshot(max_items=1)
    assert snap.truncated is True
    assert snap.warnings


def test_g1_counterexample_slow_server_timeout_produces_structured_diagnostics(capsys) -> None:
    """G1 new must-fail counterexample: real slow HTTP server exceeding timeout MUST produce
    structured ZoteroLocalAPIError (url/start/pages_fetched/elapsed/timeout), NEVER bare TimeoutError.
    """
    class SlowHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            time.sleep(0.45)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")
            except OSError:
                pass

    server = HTTPServer(("127.0.0.1", 0), SlowHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}"
        client = ZoteroLocalClient(base_url=url, timeout=0.15, retries=1, retry_backoff=0.02)
        with pytest.raises(ZoteroLocalAPIError) as exc_info:
            client.fetch_collections()

        diag = exc_info.value.to_dict()
        assert f"127.0.0.1:{port}" in diag["url"]
        assert diag["start"] == 0
        assert diag["pages_fetched"] == 0
        assert diag["timeout"] == 0.15
        assert diag["elapsed"] >= 0.15
        assert diag["attempts"] == 2

        # Verify CLI --json surfaces structured diagnostics cleanly instead of bare TimeoutError
        rc = main(["library", "health", "--zotero-url", url, "--timeout", "0.15", "--json"])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert "diagnostics" in out
        for field in ("url", "start", "pages_fetched", "elapsed", "timeout", "attempts"):
            assert field in out["diagnostics"]
        assert out["diagnostics"]["timeout"] == 0.15
    finally:
        server.shutdown()


def test_organize_plan_additive_guard_and_allow_move() -> None:
    cols, top_items, atts, kids = _sample_zotero_payloads()
    snap = ZoteroLocalClient(
        http_get=_make_fake_get(cols, top_items, atts, kids),
        sleep_fn=lambda _: None,
    ).fetch_library_snapshot(include_annotations=False)

    proposals = [
        OrganizeProposal(
            item_key="PAPER002",
            add_collections=[["Research", "AI"]],
            add_tags=["topic:electrochem"],
            rationale="Assign uncollected preprint",
        ),
        OrganizeProposal(
            item_key="PAPER001",
            add_collections=[["Archive"]],
            remove_collections=[["Research", "AI"]],
            rationale="Move out of AI",
        ),
    ]

    plan_default = build_organize_plan(snap, proposals, allow_move=False)
    assert plan_default.executable_in_m1 is False
    statuses = {e.item_key: e.status for e in plan_default.entries}
    assert statuses["PAPER002"] == "planned_additive"
    assert statuses["PAPER001"] == "blocked_requires_allow_move"

    plan_move = build_organize_plan(snap, proposals, allow_move=True)
    statuses_move = {e.item_key: e.status for e in plan_move.entries}
    assert statuses_move["PAPER001"] == "planned_move"


def test_g6_organize_writes_require_inputs_and_items_create_absent(tmp_path: Path, monkeypatch, capsys) -> None:
    from unittest.mock import Mock

    from zotbatch.importers.bridge_client import BridgeClient

    request = Mock(return_value=(404, {"error": "snapshotId not found"}))
    monkeypatch.setattr(BridgeClient, "_request", request)
    proposal = tmp_path / "p.json"
    assert main(["organize", "apply", str(proposal)]) == 2
    proposal.write_text("{", encoding="utf-8")
    assert main(["organize", "apply", str(proposal)]) == 2
    request.assert_not_called()
    assert main(["organize", "undo", "snap123"]) == 2
    request.assert_called_once_with("POST", "/v1/organize/undo", {"snapshotId": "snap123", "force": False})
    assert "404" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_create:
        main(["items", "create"])
    assert exc_create.value.code == 2

    for tool in ("zotbatch_organize_apply", "zotbatch_organize_undo", "zotbatch_items_create"):
        resp = handle_rpc_message(
            {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
        )
        assert resp is not None
        assert resp["result"]["isError"] is True
        if tool == "zotbatch_items_create":
            assert "Unknown tool" in resp["result"]["content"][0]["text"]
    assert request.call_count == 1


def test_cli_library_health_against_mock_http(capsys) -> None:
    cols, top_items, atts, kids = _sample_zotero_payloads()

    class MockZotero(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if "/collections" in self.path:
                payload = cols
            elif "itemType=attachment" in self.path:
                payload = atts
            elif "/items/top" in self.path:
                payload = top_items
            else:
                payload = []
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), MockZotero)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        rc = main(["library", "health", "--zotero-url", f"http://127.0.0.1:{port}", "--timeout", "15", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["summary"]["total_items"] == 2
        assert out["summary"]["empty_collection_count"] == 1
        assert out["annotations_loaded"] is False
    finally:
        server.shutdown()


def test_g1_counterexample_gbk_redirect_with_private_use_char(monkeypatch) -> None:
    """必红反例：stdout 被重定向时若按 locale（GBK）编码，含 U+F8FF 的标题会让 CLI 崩。

    复现真实事故：``zotbatch library health --json > out.json``。去掉 main() 里的
    _configure_stream_encoding() 后，本用例抛
    ``UnicodeEncodeError: 'gbk' codec can't encode character '\uf8ff'``。
    U+F8FF 取自实测条目 XL5ZUZUI / H3CN2Y3L（那篇 Ni-N-C）。
    """
    cols, top_items, atts, kids = _sample_zotero_payloads()
    # 挂到会进 missing_pdf_items 的那条上，确保字符真的出现在输出里
    top_items[1]["data"]["title"] = "Engineering the Ni\uf8ffN\uf8ffC Catalyst"

    class MockZotero(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if "/collections" in self.path:
                payload = cols
            elif "itemType=attachment" in self.path:
                payload = atts
            elif "/items/top" in self.path:
                payload = top_items
            else:
                payload = []
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), MockZotero)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    raw_out = io.BytesIO()
    gbk_stdout = io.TextIOWrapper(raw_out, encoding="gbk", errors="strict", newline="")
    monkeypatch.setattr(sys, "stdout", gbk_stdout)
    try:
        rc = main(
            ["library", "health", "--zotero-url", f"http://127.0.0.1:{port}", "--timeout", "15", "--json"]
        )
    finally:
        server.shutdown()
        gbk_stdout.flush()

    assert rc == 0
    text = raw_out.getvalue().decode("utf-8")
    assert "\uf8ff" in text
    assert json.loads(text)["summary"]["total_items"] == 2