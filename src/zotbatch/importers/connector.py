"""Zero-plugin Zotero 7/8 Local Connector backend (127.0.0.1:23119/connector)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from zotbatch.importers.base import BaseImporter
from zotbatch.models import ImportItemResult, ImportPlan, PlanItem


class ConnectorImporter(BaseImporter):
    """Import items via Zotero's built-in local Connector HTTP server (zero plugin needed).

    Limitations inherent to Zotero's native connector endpoint:
    - Supports `stored` attachments only (Zotero copies PDF into internal storage).
    - Saves into the currently selected collection in Zotero (cannot create nested collection trees).
    For nested collections or `linked` attachments, use `--backend bridge`.
    """

    backend_name = "connector"

    def __init__(self, base_url: str | None = None, *, timeout: float = 30.0) -> None:
        raw_url = base_url or os.environ.get("ZOTBATCH_ZOTERO_LOCAL_URL", "http://127.0.0.1:23119")
        self.base_url = raw_url.rstrip("/")
        self.timeout = timeout

    def preflight(self, plan: ImportPlan, *, dry_run: bool) -> None:
        if plan.attachment_mode == "linked":
            raise ValueError(
                "Attachment mode 'linked' is not supported by Zotero's native Connector endpoint. "
                "Use --backend bridge (with zotbatch-bridge.xpi) or --backend bibtex instead."
            )
        if dry_run:
            return
        req = urllib.request.Request(f"{self.base_url}/connector/ping", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:  # noqa: S310
                if resp.status != 200:
                    raise RuntimeError(f"Connector ping returned HTTP {resp.status}")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Zotero desktop Connector is unreachable at {self.base_url}/connector/ping ({exc}). "
                "Ensure Zotero 7/8 is running locally."
            ) from exc

    def _post_json(self, path: str, payload: dict[str, Any]) -> tuple[int, bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read()

    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        session_id = uuid.uuid4().hex
        connector_item_id = uuid.uuid4().hex[:12]

        z_item = item.metadata.to_zotero_item(extra_tags=[batch_tag])
        z_item["id"] = connector_item_id

        # Step 1: Create parent bibliographic item
        uri = item.metadata.url
        if not uri and item.file_path:
            uri = f"file:///{Path(item.file_path).resolve().as_posix()}"
        if not uri and item.metadata.doi:
            uri = f"https://doi.org/{item.metadata.doi}"
        if not uri:
            uri = "https://zotbatch.local/item"

        save_status, _ = self._post_json(
            "/connector/saveItems",
            {
                "sessionID": session_id,
                "uri": uri,
                "items": [z_item],
            },
        )
        if save_status not in {200, 201}:
            raise RuntimeError(f"Connector saveItems failed with HTTP {save_status}")

        # Step 2: Upload raw PDF binary only when a local file is present (supports metadata-only paywall items)
        if item.file_path:
            pdf_path = Path(item.file_path)
            pdf_bytes = pdf_path.read_bytes()
            # HTTP headers require ASCII/Latin-1; ensure_ascii=True escapes CJK safely for JSON.parse()
            x_meta = json.dumps(
                {
                    "sessionID": session_id,
                    "parentItemID": connector_item_id,
                    "title": pdf_path.name,
                    "url": "",
                },
                ensure_ascii=True,
            )
            att_req = urllib.request.Request(
                f"{self.base_url}/connector/saveAttachment",
                data=pdf_bytes,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(len(pdf_bytes)),
                    "X-Metadata": x_meta,
                },
                method="POST",
            )
            with urllib.request.urlopen(att_req, timeout=self.timeout) as resp:  # noqa: S310
                if resp.status not in {200, 201}:
                    raise RuntimeError(f"Connector saveAttachment failed with HTTP {resp.status}")
            note = "Imported via Zotero Local Connector (saved to active collection)"
        else:
            note = "Imported metadata-only via Zotero Local Connector (no PDF attached; saved to active collection)"
        if item.collection_path:
            note += "; note: nested collection_path requires --backend bridge"

        return ImportItemResult(
            item_id=item.item_id,
            file_path=item.file_path,
            title=item.metadata.title,
            status="created",
            backend=self.backend_name,
            collection_path=list(item.collection_path),
            attachment_mode="stored",
            # 2026-12-09 审核 §B：Connector 的 saveItems **不回传 Zotero item key**，
            #   connector_item_id 只是本会话内的临时 id，不能冒充 key；要真 key 只能事后
            #   用 Local API 按 tag 反查（/api/users/0/items?tag=zotbatch:batch-...）。
            zotero_item_key=None,
            reason=note,
        )
