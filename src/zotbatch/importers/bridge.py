"""Lightweight Zotero 7/8 Bridge backend (nested collections + Stored/Linked + rollback)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from zotbatch.importers.base import BaseImporter
from zotbatch.models import ImportItemResult, ImportPlan, PlanItem


def _bridge_config(token_file: Path | None) -> dict[str, Any]:
    path = token_file or (Path.home() / ".zotbatch" / "bridge-token.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def discover_bridge_port(token_file: Path | None = None) -> int:
    """Use only an integer TCP port written by the plugin."""
    port = _bridge_config(token_file).get("port")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        return port
    return 23120


def discover_bridge_token(explicit_token: str | None = None, token_file: Path | None = None) -> str:
    """Resolve the Bridge Bearer token from argument, env var, or ~/.zotbatch/bridge-token.json."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("ZOTBATCH_BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return str(_bridge_config(token_file).get("token") or "").strip()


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
        raw_url = (
            base_url
            or os.environ.get("ZOTBATCH_BRIDGE_URL", "").strip()
            or f"http://127.0.0.1:{discover_bridge_port(token_file)}"
        )
        self.base_url = raw_url.rstrip("/")
        self.token = discover_bridge_token(token, token_file=token_file)
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                return int(resp.status), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body)
            except Exception:  # noqa: BLE001
                parsed = {"error": err_body}
            return int(exc.code), parsed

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
