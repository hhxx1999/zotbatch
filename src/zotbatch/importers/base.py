"""Base importer runner and idempotent JSONL checkpoint store."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Protocol, runtime_checkable

from zotbatch.models import (
    ImportItemResult,
    ImportPlan,
    ImportRunReport,
    PlanItem,
    utc_now_iso,
)


@runtime_checkable
class ZoteroWriteBackend(Protocol):
    """Write-layer abstraction supporting local Bridge, Connector, BibTeX, and future Web API (M3)."""

    backend_name: str

    def preflight(self, plan: ImportPlan, *, dry_run: bool) -> None: ...

    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult: ...

    def run(
        self,
        plan: ImportPlan,
        *,
        dry_run: bool = False,
        include_review: bool = False,
        checkpoint_path: Path | None = None,
        resume: bool = False,
    ) -> ImportRunReport: ...


class CheckpointStore:
    """Append-only JSONL checkpoint store enabling safe `--resume` after interruptions."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, ImportItemResult]:
        if not self.path.exists():
            return {}
        results: dict[str, ImportItemResult] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = ImportItemResult.from_dict(json.loads(line))
                results[rec.item_id] = rec
            except Exception:  # noqa: BLE001
                continue
        return results

    def append(self, result: ImportItemResult) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")


class BaseImporter(ABC):
    """Common execution engine shared by all import backends."""

    backend_name: str = "base"

    def preflight(self, plan: ImportPlan, *, dry_run: bool) -> None:  # noqa: B027
        """Optional backend health / compatibility check before processing items."""

    @abstractmethod
    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        """Import a single actionable PlanItem."""

    def finalize(self, plan: ImportPlan, results: list[ImportItemResult], *, dry_run: bool) -> dict[str, str]:
        """Optional hook to flush output files (e.g. BibTeX) and return artifact paths."""
        return {}

    def run(
        self,
        plan: ImportPlan,
        *,
        dry_run: bool = False,
        include_review: bool = False,
        checkpoint_path: Path | None = None,
        resume: bool = False,
    ) -> ImportRunReport:
        """Execute an ImportPlan with optional dry-run and idempotent checkpoint resume."""
        started_at = utc_now_iso()
        batch_tag = f"zotbatch:batch-{plan.batch_id}"

        self.preflight(plan, dry_run=dry_run)

        store = CheckpointStore(checkpoint_path) if checkpoint_path else None
        prior: dict[str, ImportItemResult] = store.load() if (store and resume) else {}

        results: list[ImportItemResult] = []
        for item in plan.items:
            if item.item_id in prior and prior[item.item_id].status == "created":
                cached = prior[item.item_id]
                cached.reason = cached.reason or "Already completed in prior checkpoint"
                results.append(cached)
                continue

            if item.action == "skip_duplicate":
                res = ImportItemResult(
                    item_id=item.item_id,
                    file_path=item.file_path,
                    title=item.metadata.title,
                    status="skipped",
                    backend=self.backend_name,
                    collection_path=list(item.collection_path),
                    attachment_mode=item.attachment_mode,
                    reason=item.reason,
                )
            elif item.action == "failed":
                res = ImportItemResult(
                    item_id=item.item_id,
                    file_path=item.file_path,
                    title=item.metadata.title,
                    status="failed",
                    backend=self.backend_name,
                    collection_path=list(item.collection_path),
                    attachment_mode=item.attachment_mode,
                    reason=item.reason,
                    error=item.reason,
                )
            elif item.action == "needs_review" and not include_review:
                res = ImportItemResult(
                    item_id=item.item_id,
                    file_path=item.file_path,
                    title=item.metadata.title,
                    status="needs_review",
                    backend=self.backend_name,
                    collection_path=list(item.collection_path),
                    attachment_mode=item.attachment_mode,
                    reason=item.reason,
                )
            elif dry_run:
                res = ImportItemResult(
                    item_id=item.item_id,
                    file_path=item.file_path,
                    title=item.metadata.title,
                    status="dry_run",
                    backend=self.backend_name,
                    collection_path=list(item.collection_path),
                    attachment_mode=item.attachment_mode,
                    reason=f"Would import via {self.backend_name} ({item.attachment_mode})",
                )
            else:
                try:
                    res = self.import_item(item, batch_tag=batch_tag)
                except Exception as exc:  # noqa: BLE001
                    res = ImportItemResult(
                        item_id=item.item_id,
                        file_path=item.file_path,
                        title=item.metadata.title,
                        status="failed",
                        backend=self.backend_name,
                        collection_path=list(item.collection_path),
                        attachment_mode=item.attachment_mode,
                        reason="Backend error during import",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                if store and not dry_run:
                    store.append(res)

            results.append(res)

        artifacts = self.finalize(plan, results, dry_run=dry_run)
        finished_at = utc_now_iso()

        return ImportRunReport(
            batch_id=plan.batch_id,
            backend=self.backend_name,
            dry_run=dry_run,
            started_at=started_at,
            finished_at=finished_at,
            attachment_mode=plan.attachment_mode,
            batch_tag=batch_tag,
            results=results,
            artifacts=artifacts,
        )
