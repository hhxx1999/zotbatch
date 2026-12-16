"""Lightweight Zotero 7/8 Bridge backend (nested collections + Stored/Linked + rollback)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from zotbatch.importers.base import BaseImporter
from zotbatch.importers.bridge_client import (
    BridgeClient,
    discover_bridge_port,
    discover_bridge_token,
)
from zotbatch.models import ImportItemResult, ImportPlan, PlanItem

__all__ = ["BridgeImporter", "discover_bridge_port", "discover_bridge_token"]


class BridgeImporter(BaseImporter):
    """Import items through the localhost-only ZotBatch Bridge Zotero 7/8+ plugin."""

    backend_name = "bridge"

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        token_file: Path | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._client = BridgeClient(base_url, token=token, token_file=token_file, timeout=timeout)

    @property
    def base_url(self) -> str:
        return self._client.base_url

    @property
    def token(self) -> str:
        return self._client.token

    @property
    def timeout(self) -> float:
        return self._client.timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        return self._client._request(method, path, payload)

    def health(self) -> tuple[bool, dict[str, Any]]:
        """Check whether the ZotBatch Bridge plugin is reachable."""
        try:
            status, data = self._request("GET", "/health")
            return status == 200, data
        except Exception as exc:  # noqa: BLE001
            return False, {"error": str(exc)}

    def preflight(self, plan: ImportPlan, *, dry_run: bool) -> None:
        if dry_run:
            return
        ok, info = self.health()
        if not ok:
            raise RuntimeError(
                f"ZotBatch Bridge is unreachable at {self.base_url} ({info.get('error', 'no response')}). "
                "Install & enable dist/zotbatch-bridge.xpi in Zotero 7/8, or switch to --backend connector / bibtex."
            )

    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        if not item.file_path:
            return ImportItemResult(
                item_id=item.item_id,
                file_path="",
                title=item.metadata.title,
                status="skipped",
                backend=self.backend_name,
                collection_path=list(item.collection_path),
                attachment_mode=item.attachment_mode,
                reason=(
                    "deferred_no_pdf: Bridge PDF import requires a local PDF filePath; "
                    "use --backend connector or --backend bibtex for metadata-only items "
                    "(Bridge HTTP supports POST /v1/items/create, but the CLI and MCP do not call it)."
                ),
            )
        payload = {
            "item": item.metadata.to_zotero_item(extra_tags=[batch_tag]),
            "filePath": str(Path(item.file_path).resolve()),
            "fileName": Path(item.file_path).name,
            "attachmentMode": item.attachment_mode,
            "collectionPath": item.collection_path,
            "batchTag": batch_tag,
            # Stable for a given file inside a given batch: the Bridge answers a replay
            # with the original item instead of creating a duplicate.
            "idempotencyKey": f"{batch_tag}:{item.sha256}",
        }
        status, data = self._request("POST", "/v1/items/import", payload)
        if status not in {200, 201}:
            raise RuntimeError(f"Bridge HTTP {status}: {data.get('error', data)}")

        replayed = bool(data.get("duplicate"))
        return ImportItemResult(
            item_id=item.item_id,
            file_path=item.file_path,
            title=item.metadata.title,
            status="created",
            backend=self.backend_name,
            collection_path=list(item.collection_path),
            attachment_mode=item.attachment_mode,
            zotero_item_key=data.get("itemKey"),
            zotero_attachment_key=data.get("attachmentKey"),
            reason=(
                "Already imported (idempotent replay of the same file)"
                if replayed
                else "Imported via ZotBatch Bridge"
            ),
        )

    def rollback_batch(self, batch_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Move all Zotero items tagged with `zotbatch:batch-<batch_id>` to trash."""
        batch_tag = batch_id if batch_id.startswith("zotbatch:batch-") else f"zotbatch:batch-{batch_id}"
        status, data = self._request(
            "POST",
            "/v1/batches/rollback",
            {"batchTag": batch_tag, "dryRun": dry_run},
        )
        if status != 200:
            raise RuntimeError(f"Bridge rollback failed (HTTP {status}): {data.get('error', data)}")
        return data
