"""HTTP contract for the local review page; no browser is needed."""

from __future__ import annotations

import copy
import http.client
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import zotbatch.web as web
from zotbatch.web import make_server, read_plan, reviewed_path


def _plan() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "batch_id": "review-test",
        "created_at": "2026-12-13T00:00:00Z",
        "root_dir": "/papers",
        "attachment_mode": "stored",
        "root_collection": None,
        "min_confidence": 0.4,
        "zotero_checked": False,
        "zotero_indexed_items": 0,
        "zotero_index_truncated": False,
        "dedup_warnings": [],
        "summary": {"total": 1, "create": 1, "skip_duplicate": 0, "needs_review": 0, "failed": 0},
        "items": [{
            "item_id": "paper-1", "file_path": "/papers/paper.pdf",
            "relative_path": "paper.pdf", "sha256": "abc", "action": "create",
            "reason": "Ready", "collection_path": ["Old"],
            "attachment_mode": "stored", "metadata": {"title": "A paper", "year": "2024", "doi": "10.1/test"},
            "duplicate_of": None, "is_likely_scanned": False,
        }],
    }


@contextmanager
def _running(path: Path) -> Iterator[int]:
    server = make_server(path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(port: int, method: str, path: str, body: bytes | None = None, *, origin: bool = True) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    headers = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if origin:
        headers["Origin"] = f"http://127.0.0.1:{port}"
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_review_get_post_and_source_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan()), encoding="utf-8")
    before = path.read_bytes()
    edited = copy.deepcopy(_plan())
    edited["items"][0]["collection_path"] = ["Research", "2026"]
    edited["items"][0]["action"] = "skip_duplicate"
    edited["items"][0]["reason"] = "Skipped in local review"

    with _running(path) as port:
        status, body = _request(port, "GET", "/")
        assert status == 200 and b"/app.js" in body
        status, body = _request(port, "GET", "/api/plan")
        assert status == 200 and json.loads(body) == _plan()
        status, body = _request(port, "POST", "/api/plan", json.dumps(edited).encode())
        assert status == 201
        assert json.loads(body)["path"] == str(reviewed_path(path).resolve())
        status, _ = _request(port, "POST", "/api/plan", json.dumps(edited).encode())
        assert status == 409

    saved = read_plan(reviewed_path(path))
    assert saved["items"][0]["collection_path"] == ["Research", "2026"]
    assert saved["items"][0]["action"] == "skip_duplicate"
    assert saved["summary"]["skip_duplicate"] == 1
    assert path.read_bytes() == before


def test_invalid_json_and_protected_edit_rejected(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan()), encoding="utf-8")
    with _running(path) as port:
        status, _ = _request(port, "POST", "/api/plan", b"{broken")
        assert status == 400
        edited = _plan()
        edited["items"][0]["metadata"]["title"] = "Changed"
        status, _ = _request(port, "POST", "/api/plan", json.dumps(edited).encode())
        assert status == 400
        status, _ = _request(port, "POST", "/api/plan", json.dumps(_plan()).encode(), origin=False)
        assert status == 403
    assert not reviewed_path(path).exists()


def test_rejected_post_drains_large_body(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan()), encoding="utf-8")
    with _running(path) as port:
        status, body = _request(port, "POST", "/api/plan", b"x" * (512 * 1024), origin=False)
        assert status == 403
        assert json.loads(body) == {"error": "Invalid Origin header"}
    assert not reviewed_path(path).exists()


def test_static_assets_work_without_package_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan()), encoding="utf-8")
    monkeypatch.setattr(web, "_ASSETS", tmp_path / "absent-assets")
    with _running(path) as port:
        for route, name in (("/", "index.html"), ("/app.js", "app.js"), ("/style.css", "style.css")):
            status, body = _request(port, "GET", route)
            assert status == 200
            assert body == (Path(web.__file__).with_suffix("") / name).read_bytes()


def test_non_loopback_bind_rejected(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan()), encoding="utf-8")
    with pytest.raises(ValueError, match="127.0.0.1"):
        make_server(path, host="0.0.0.0")
