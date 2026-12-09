"""Tests for dry-run planning, in-batch deduplication, and Zotero Local API dedup."""

from __future__ import annotations

from zotbatch.models import MetadataRecord, ResolvedEntry, ScanRecord
from zotbatch.planner import build_import_plan
from zotbatch.zotero_local import ExistingLibraryIndex


def _entry(name: str, sha: str, title: str, *, doi: str = "", year: str = "2024", conf: float = 0.9) -> ResolvedEntry:
    scan = ScanRecord(
        file_path=f"/papers/{name}",
        relative_path=name,
        file_name=name,
        size_bytes=500,
        sha256=sha,
        collection_path=["TopicA"],
    )
    meta = MetadataRecord(title=title, doi=doi, year=year, confidence=conf, source="crossref")
    return ResolvedEntry(scan=scan, metadata=meta)


def test_planner_detects_batch_and_zotero_duplicates_and_low_confidence() -> None:
    entries = [
        _entry("p1.pdf", "1" * 64, "Fresh Paper One", doi="10.1000/fresh1", conf=0.95),
        _entry("p1_dup_hash.pdf", "1" * 64, "Fresh Paper One Copy", doi="", conf=0.95),
        _entry("p_in_zotero.pdf", "2" * 64, "Already Stored Paper", doi="10.1000/existing", conf=0.95),
        _entry("p_low_conf.pdf", "3" * 64, "Scanned Mystery Doc", doi="", conf=0.20),
    ]
    lib = ExistingLibraryIndex(
        reachable=True,
        dois={"10.1000/existing": "ZKEY1234"},
        item_count=1,
    )

    plan = build_import_plan(
        entries,
        root_dir="/papers",
        attachment_mode="linked",
        min_confidence=0.40,
        library_index=lib,
        batch_id="batchtest1",
    )

    actions = {item.relative_path: item.action for item in plan.items}
    assert actions["p1.pdf"] == "create"
    assert actions["p1_dup_hash.pdf"] == "skip_duplicate"
    assert actions["p_in_zotero.pdf"] == "skip_duplicate"
    assert actions["p_low_conf.pdf"] == "needs_review"

    z_dup = next(i for i in plan.items if i.relative_path == "p_in_zotero.pdf")
    assert z_dup.duplicate_of == "zotero:ZKEY1234"
    assert plan.summary() == {
        "total": 4,
        "create": 1,
        "skip_duplicate": 2,
        "needs_review": 1,
        "failed": 0,
    }
