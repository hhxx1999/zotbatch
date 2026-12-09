"""Contracts that must never regress: dedup completeness and idempotent imports."""

from __future__ import annotations

import json

import pytest

from zotbatch.importers.bridge import BridgeImporter
from zotbatch.models import MetadataRecord, PlanItem, ResolvedEntry, ScanRecord
from zotbatch.planner import build_import_plan
from zotbatch.zotero_local import ZoteroLocalClient


def _fake_library(total: int):
    """Return an http_get that serves `total` Zotero items 100 per page."""
    items = [
        {
            "key": f"K{i:05d}",
            "data": {
                "itemType": "journalArticle",
                "title": f"Paper number {i}",
                "DOI": f"10.1000/{i}",
                "date": "2024",
            },
        }
        for i in range(total)
    ]
    calls = {"count": 0}

    def http_get(url: str, headers: dict, timeout: float) -> tuple[int, bytes]:
        calls["count"] += 1
        query = url.split("?")[1]
        params = dict(part.split("=") for part in query.split("&"))
        start = int(params["start"])
        limit = int(params["limit"])
        return 200, json.dumps(items[start : start + limit]).encode("utf-8")

    return http_get, calls


def test_dedup_index_paginates_past_the_old_2000_item_cliff() -> None:
    http_get, calls = _fake_library(2500)

    index = ZoteroLocalClient(http_get=http_get).fetch_dedup_index(limit=100)

    assert index.reachable is True
    assert index.truncated is False
    assert index.item_count == 2500
    assert index.pages_fetched == 25
    assert calls["count"] == 26  # 25 full pages + the empty final page
    assert "10.1000/2499" in index.dois


def test_dedup_index_declares_a_cap_instead_of_claiming_completeness() -> None:
    http_get, _ = _fake_library(2500)

    index = ZoteroLocalClient(http_get=http_get).fetch_dedup_index(limit=100, max_items=300)

    assert index.truncated is True
    assert index.item_count >= 300


def test_unreachable_library_becomes_a_warning_not_a_silent_pass() -> None:
    def http_get(url: str, headers: dict, timeout: float) -> tuple[int, bytes]:
        raise OSError("connection refused")

    index = ZoteroLocalClient(http_get=http_get).fetch_dedup_index()

    assert index.reachable is False
    plan = build_import_plan([], library_index=index, batch_id="b-unreachable")
    assert plan.zotero_checked is False
    assert plan.dedup_warnings and "did NOT run" in plan.dedup_warnings[0]


def test_truncated_index_propagates_into_the_plan() -> None:
    http_get, _ = _fake_library(2500)

    index = ZoteroLocalClient(http_get=http_get).fetch_dedup_index(limit=100, max_pages=3)
    plan = build_import_plan([], library_index=index, batch_id="b-truncated")

    assert plan.zotero_indexed_items == index.item_count
    assert plan.zotero_index_truncated is True
    assert any("INCOMPLETE" in warning for warning in plan.dedup_warnings)


def _plan_item() -> PlanItem:
    scan = ScanRecord(
        file_path="/papers/one.pdf",
        relative_path="one.pdf",
        file_name="one.pdf",
        size_bytes=100,
        sha256="a" * 64,
        collection_path=["Lab"],
    )
    meta = MetadataRecord(title="A Paper", year="2024", confidence=0.9, source="crossref")
    return PlanItem(
        item_id="item-0001-aaaaaaaa",
        file_path=scan.file_path,
        relative_path=scan.relative_path,
        sha256=scan.sha256,
        action="create",
        reason="ready",
        collection_path=["Lab"],
        attachment_mode="stored",
        metadata=meta,
    )


def test_bridge_sends_stable_idempotency_key_and_maps_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict] = []

    def fake_request(self, method, path, payload=None):  # noqa: ANN001, ANN202
        captured.append(payload or {})
        return 200, {
            "ok": True,
            "itemKey": "ITEM0001",
            "attachmentKey": "ATT0001",
            "duplicate": True,
        }

    monkeypatch.setattr(BridgeImporter, "_request", fake_request)

    result = BridgeImporter(token="t").import_item(_plan_item(), batch_tag="zotbatch:batch-abc")

    assert captured[0]["idempotencyKey"] == "zotbatch:batch-abc:" + "a" * 64
    assert result.status == "created"
    assert "idempotent replay" in result.reason
    assert result.zotero_item_key == "ITEM0001"
