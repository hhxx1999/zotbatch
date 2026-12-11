"""Zero-plugin Zotero 7/8 Local Connector backend (127.0.0.1:23119/connector)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, cast

from zotbatch.importers.base import BaseImporter
from zotbatch.models import ImportItemResult, ImportPlan, PlanItem


class ConnectorImporter(BaseImporter):
    """Import items via Zotero's built-in local Connector HTTP server (zero plugin needed).

    Limitations inherent to Zotero's native connector endpoint:
    - Supports `stored` attachments only (Zotero copies PDF into internal storage).
    - Saves into the currently selected collection in Zotero (cannot create nested collection trees).
    For nested collections or `linked` attachments, use `--backend bridge`.

    Recognition mode (`recognize=True`, CLI `--recognize`):
    - Uploads each PDF via `/connector/saveStandaloneAttachment`, which runs Zotero's own
      "auto-recognize PDF" pipeline and fills the bibliographic metadata from the PDF itself.
    - Waits on `/connector/getRecognizedItem`: HTTP 200 = a parent item was recognized;
      HTTP 204 = Zotero stored the PDF but could not recognize it.
    - On 204 the standalone PDF is **left** in the library as a top-level attachment and the
      item is reported as `needs_review`; we never upload the same PDF twice, so a failed
      recognition cannot create a duplicate item.
    - Items created this way carry **no** `zotbatch:batch-*` tag (Zotero creates them), so
      `zotbatch rollback` cannot target them. Use `--backend bridge` when batch rollback matters.
    """

    backend_name = "connector"

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = 30.0,
        recognize: bool = False,
        recognize_timeout: float = 120.0,
    ) -> None:
        raw_url = base_url or os.environ.get("ZOTBATCH_ZOTERO_LOCAL_URL", "http://127.0.0.1:23119")
        self.base_url = raw_url.rstrip("/")
        self.timeout = timeout
        self.recognize = recognize
        # Recognition waits on Zotero's PDF worker + Crossref lookup, which can take a while.
        self.recognize_timeout = recognize_timeout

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

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _post_json(self, path: str, payload: dict[str, Any], *, timeout: float | None = None) -> tuple[int, bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read()

    def _post_pdf(
        self, path: str, pdf_bytes: bytes, x_metadata: str, *, timeout: float | None = None
    ) -> tuple[int, bytes]:
        # HTTP headers must stay ASCII/Latin-1; callers build X-Metadata with ensure_ascii=True.
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=pdf_bytes,
            headers={
                "Content-Type": "application/pdf",
                "Content-Length": str(len(pdf_bytes)),
                "X-Metadata": x_metadata,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read()

    def _item_url(self, item: PlanItem) -> str:
        uri = item.metadata.url
        if not uri and item.file_path:
            uri = f"file:///{Path(item.file_path).resolve().as_posix()}"
        if not uri and item.metadata.doi:
            uri = f"https://doi.org/{item.metadata.doi}"
        return uri or "https://zotbatch.local/item"

    def _lookup_item_key(self, doi: str | None, title: str) -> str | None:
        """Best-effort lookup of the real Zotero item key after auto-recognition.

        The connector endpoint does not return the created item key, so we ask the
        read-only Local API. Failure to find the key must never fail the import.
        """
        query = (doi or title or "").strip()
        if not query:
            return None
        try:
            url = (
                f"{self.base_url}/api/users/0/items"
                f"?q={urllib.parse.quote(query)}&limit=10"
            )
            with urllib.request.urlopen(url, timeout=10.0) as resp:  # noqa: S310
                entries = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(entries, list):
            return None
        doi_norm = (doi or "").strip().lower()
        for entry in entries:
            data = entry.get("data") or {}
            if doi_norm:
                if str(data.get("DOI", "")).strip().lower() == doi_norm:
                    return cast(str | None, entry.get("key"))
            elif str(data.get("title", "")).strip() == title.strip():
                return cast(str | None, entry.get("key"))
        return None

    # ------------------------------------------------------------------
    # Legacy flow: create parent item from resolved metadata, attach PDF as child
    # ------------------------------------------------------------------

    def _import_legacy(
        self, item: PlanItem, *, batch_tag: str, note_prefix: str = ""
    ) -> ImportItemResult:
        session_id = uuid.uuid4().hex
        connector_item_id = uuid.uuid4().hex[:12]

        z_item = item.metadata.to_zotero_item(extra_tags=[batch_tag])
        z_item["id"] = connector_item_id

        save_status, _ = self._post_json(
            "/connector/saveItems",
            {
                "sessionID": session_id,
                "uri": self._item_url(item),
                "items": [z_item],
            },
        )
        if save_status not in {200, 201}:
            raise RuntimeError(f"Connector saveItems failed with HTTP {save_status}")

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
            att_status, _ = self._post_pdf("/connector/saveAttachment", pdf_bytes, x_meta)
            if att_status not in {200, 201}:
                raise RuntimeError(f"Connector saveAttachment failed with HTTP {att_status}")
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
            reason=note_prefix + note,
        )

    # ------------------------------------------------------------------
    # Recognition flow: let Zotero read the PDF and create the parent item itself
    # ------------------------------------------------------------------

    def _import_with_recognition(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        pdf_path = Path(item.file_path) if item.file_path else None
        if pdf_path is None or not pdf_path.is_file():
            # Nothing to recognize (metadata-only row): use the legacy metadata write.
            return self._import_legacy(item, batch_tag=batch_tag, note_prefix="No local PDF; ")

        session_id = uuid.uuid4().hex
        pdf_bytes = pdf_path.read_bytes()
        x_meta = json.dumps(
            {
                "sessionID": session_id,
                "url": self._item_url(item),
                "title": pdf_path.name,
            },
            ensure_ascii=True,
        )

        # Step 1: store the PDF as a top-level (standalone) attachment so Zotero's
        # auto-recognition pipeline runs.
        #
        # Re-upload safety (superagent B1): only a *definitive* "endpoint missing"
        # answer (404/405/501) may fall back to the legacy upload, because nothing was
        # stored. Timeouts, connection resets and 5xx mean the server may already have
        # the PDF, so we mark the row needs_review and never upload it a second time.
        try:
            status, raw = self._post_pdf(
                "/connector/saveStandaloneAttachment",
                pdf_bytes,
                x_meta,
                timeout=self.timeout,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 405, 501}:
                return self._import_legacy(
                    item,
                    batch_tag=batch_tag,
                    note_prefix="Standalone endpoint missing; ",
                )
            return self._upload_outcome_unknown(item, f"HTTP {exc.code}")
        except Exception:  # noqa: BLE001 - timeout / reset: the upload may have landed
            return self._upload_outcome_unknown(item, "transport error")
        if status not in {200, 201}:
            return self._upload_outcome_unknown(item, f"HTTP {status}")

        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            payload = {}
        if payload.get("canRecognize") is False:
            return ImportItemResult(
                item_id=item.item_id,
                file_path=item.file_path,
                title=item.metadata.title,
                status="needs_review",
                backend=self.backend_name,
                collection_path=list(item.collection_path),
                attachment_mode="stored",
                reason=(
                    "Standalone PDF stored but Zotero reports it cannot auto-recognize "
                    "(not a PDF/EPUB attachment); no bibliographic item was created."
                ),
            )

        # Step 2: wait for Zotero to finish recognition. 200 = parent item created,
        # 204 = recognition yielded nothing.
        try:
            rec_status, _ = self._post_json(
                "/connector/getRecognizedItem",
                {"sessionID": session_id},
                timeout=self.recognize_timeout,
            )
        except Exception:  # noqa: BLE001
            rec_status = 0

        if rec_status == 200:
            key = self._lookup_item_key(item.metadata.doi, item.metadata.title)
            reason = (
                "Imported as standalone PDF; Zotero auto-recognized the metadata "
                "(resolved plan metadata unused). No batch tag: use --backend bridge "
                "when batch rollback matters."
            )
            if not key:
                reason += " Item key not found via Local API yet."
            return ImportItemResult(
                item_id=item.item_id,
                file_path=item.file_path,
                title=item.metadata.title,
                status="created",
                backend=self.backend_name,
                collection_path=list(item.collection_path),
                attachment_mode="stored",
                zotero_item_key=key,
                reason=reason,
            )

        # Recognition failed (204/other). The PDF is already stored, so re-uploading it
        # would duplicate the file. Leave it as a top-level attachment for manual review.
        return ImportItemResult(
            item_id=item.item_id,
            file_path=item.file_path,
            title=item.metadata.title,
            status="needs_review",
            backend=self.backend_name,
            collection_path=list(item.collection_path),
            attachment_mode="stored",
            reason=(
                "Standalone PDF stored by Zotero but auto-recognition returned no parent "
                f"(HTTP {rec_status}). Left as a top-level PDF attachment: retry "
                "'Retrieve Metadata for PDF' in Zotero, or drag it onto a parent item. "
                "Re-uploading would have duplicated the file."
            ),
        )

    def _upload_outcome_unknown(self, item: PlanItem, detail: str) -> ImportItemResult:
        """The standalone upload may or may not have landed; never upload it again.

        Superagent B1: falling back to `_import_legacy` after a timeout/connection reset
        would re-send the same PDF and create a second parent item. The PDF might already
        be stored, so the row becomes `needs_review` and the file is left untouched.
        """
        title = Path(item.file_path).name if item.file_path else item.metadata.title
        return ImportItemResult(
            item_id=item.item_id,
            file_path=item.file_path,
            title=item.metadata.title,
            status="needs_review",
            backend=self.backend_name,
            collection_path=list(item.collection_path),
            attachment_mode="stored",
            reason=(
                f"Standalone upload outcome unknown ({detail}); the PDF may already be in "
                f"the library as a top-level attachment '{title}'. Not retried to avoid a "
                "duplicate: check the library and retry 'Retrieve Metadata for PDF' or "
                "re-import manually if it is missing."
            ),
        )

    # ------------------------------------------------------------------

    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        if self.recognize:
            return self._import_with_recognition(item, batch_tag=batch_tag)
        return self._import_legacy(item, batch_tag=batch_tag)
