"""Dry-run planner and deduplication gate."""

from __future__ import annotations

import uuid
from pathlib import Path

from zotbatch.models import (
    AttachmentMode,
    ImportPlan,
    PlanAction,
    PlanItem,
    ResolvedEntry,
    utc_now_iso,
)
from zotbatch.providers import normalize_title
from zotbatch.zotero_local import ExistingLibraryIndex


def build_import_plan(
    entries: list[ResolvedEntry],
    *,
    root_dir: str = "",
    attachment_mode: AttachmentMode = "stored",
    root_collection: str | None = None,
    min_confidence: float = 0.40,
    library_index: ExistingLibraryIndex | None = None,
    batch_id: str | None = None,
) -> ImportPlan:
    """Evaluate resolved PDFs against in-batch and Zotero library duplicates."""
    effective_batch_id = batch_id or uuid.uuid4().hex[:10]
    index = library_index or ExistingLibraryIndex()

    seen_hashes: dict[str, str] = {}
    seen_dois: dict[str, str] = {}
    seen_title_years: dict[tuple[str, str], str] = {}

    plan_items: list[PlanItem] = []

    for idx, entry in enumerate(entries, start=1):
        scan = entry.scan
        meta = entry.metadata
        item_id = f"item-{idx:04d}-{scan.sha256[:8]}"

        action: PlanAction = "create"
        reason = f"Ready to import (source={meta.source}, confidence={meta.confidence:.2f})"
        duplicate_of: str | None = None

        norm_doi = meta.doi.strip().lower()
        norm_title = normalize_title(meta.title)
        fname_lower = Path(scan.file_path).name.lower()

        # 1. Hard failure check
        if scan.error and not scan.extracted_text and not meta.title:
            action = "failed"
            reason = f"Unreadable PDF: {scan.error}"
        # 2. In-batch content hash duplicate
        elif scan.sha256 in seen_hashes:
            action = "skip_duplicate"
            duplicate_of = f"batch:{seen_hashes[scan.sha256]}"
            reason = f"Duplicate PDF content (SHA-256) already queued in this batch ({duplicate_of})"
        # 3. In-batch DOI duplicate
        elif norm_doi and norm_doi in seen_dois:
            action = "skip_duplicate"
            duplicate_of = f"batch:{seen_dois[norm_doi]}"
            reason = f"Duplicate DOI ({norm_doi}) already queued in this batch ({duplicate_of})"
        # 4. Existing Zotero library duplicate by DOI
        elif index.reachable and norm_doi and norm_doi in index.dois:
            action = "skip_duplicate"
            duplicate_of = f"zotero:{index.dois[norm_doi]}"
            reason = f"DOI ({norm_doi}) already exists in Zotero library ({duplicate_of})"
        # 5. Existing Zotero library duplicate by normalized title + year
        elif index.reachable and norm_title and meta.year and (norm_title, meta.year) in index.title_years:
            action = "skip_duplicate"
            duplicate_of = f"zotero:{index.title_years[(norm_title, meta.year)]}"
            reason = f"Title+Year already exists in Zotero library ({duplicate_of})"
        # 6. Existing Zotero library duplicate by exact attachment filename (when no DOI)
        elif index.reachable and not norm_doi and fname_lower in index.attachment_filenames:
            action = "skip_duplicate"
            duplicate_of = f"zotero:{index.attachment_filenames[fname_lower]}"
            reason = f"Attachment filename ({fname_lower}) already exists in Zotero library ({duplicate_of})"
        # 7. In-batch title+year duplicate
        elif norm_title and meta.year and (norm_title, meta.year) in seen_title_years:
            action = "skip_duplicate"
            duplicate_of = f"batch:{seen_title_years[(norm_title, meta.year)]}"
            reason = f"Duplicate Title+Year already queued in this batch ({duplicate_of})"
        # 8. Low confidence / scanned PDF review gate
        elif meta.confidence < min_confidence:
            action = "needs_review"
            reason = (
                f"Metadata confidence ({meta.confidence:.2f}) below threshold ({min_confidence:.2f}); "
                "review title/authors or pass --include-review to import anyway."
            )

        if action in {"create", "needs_review"}:
            seen_hashes.setdefault(scan.sha256, item_id)
            if norm_doi:
                seen_dois.setdefault(norm_doi, item_id)
            if norm_title and meta.year:
                seen_title_years.setdefault((norm_title, meta.year), item_id)

        plan_items.append(
            PlanItem(
                item_id=item_id,
                file_path=scan.file_path,
                relative_path=scan.relative_path,
                sha256=scan.sha256,
                action=action,
                reason=reason,
                collection_path=list(scan.collection_path),
                attachment_mode=attachment_mode,
                metadata=meta,
                duplicate_of=duplicate_of,
                is_likely_scanned=scan.is_likely_scanned,
            )
        )

    dedup_warnings = _dedup_warnings(index)

    return ImportPlan(
        batch_id=effective_batch_id,
        created_at=utc_now_iso(),
        root_dir=root_dir,
        attachment_mode=attachment_mode,
        root_collection=root_collection,
        min_confidence=min_confidence,
        zotero_checked=index.reachable,
        zotero_indexed_items=index.item_count,
        zotero_index_truncated=index.truncated,
        dedup_warnings=dedup_warnings,
        items=plan_items,
    )


def _dedup_warnings(index: ExistingLibraryIndex) -> list[str]:
    """Turn a missing or partial dedup run into an explicit, machine-readable warning."""
    if not index.reachable:
        return [
            "Zotero duplicate check did NOT run (Local API unreachable): papers already in your "
            "library were not detected. Start Zotero and re-run `plan` before importing."
        ]
    if index.truncated:
        return [
            f"Zotero duplicate check is INCOMPLETE: only the first {index.item_count} library items "
            "were compared (pagination cap reached). Duplicates outside that window were NOT detected."
        ]
    return []
