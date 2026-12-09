"""Read-only client for Zotero 7/8 built-in Local API (http://127.0.0.1:23119/api/)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from zotbatch.providers import HttpGetFn, default_http_get, normalize_title


@dataclass
class ExistingLibraryIndex:
    """In-memory deduplication index fetched from Zotero's read-only Local API."""

    reachable: bool = False
    dois: dict[str, str] = field(default_factory=dict)  # lower(doi) -> itemKey
    title_years: dict[tuple[str, str], str] = field(default_factory=dict)  # (norm_title, year) -> itemKey
    titles: dict[str, str] = field(default_factory=dict)  # norm_title -> itemKey
    attachment_filenames: dict[str, str] = field(default_factory=dict)  # lower(filename) -> itemKey
    item_count: int = 0
    error: str | None = None


class ZoteroLocalClient:
    """Interact with Zotero 7/8 local HTTP server for health checks and dedup index."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = 5.0,
        http_get: HttpGetFn = default_http_get,
    ) -> None:
        raw_url = base_url or os.environ.get("ZOTBATCH_ZOTERO_LOCAL_URL", "http://127.0.0.1:23119")
        self.base_url = raw_url.rstrip("/")
        self.timeout = timeout
        self.http_get = http_get

    def ping_connector(self) -> bool:
        """Check whether Zotero desktop connector server is alive."""
        try:
            status, _ = self.http_get(f"{self.base_url}/connector/ping", {}, self.timeout)
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def fetch_dedup_index(self, *, limit: int = 100, max_pages: int = 20) -> ExistingLibraryIndex:
        """Paginate Zotero's read-only Local API to build a deduplication index."""
        index = ExistingLibraryIndex()
        headers = {"Zotero-API-Version": "3", "Accept": "application/json"}
        start = 0

        for _ in range(max_pages):
            url = f"{self.base_url}/api/users/0/items?limit={limit}&start={start}&format=json"
            try:
                status, body = self.http_get(url, headers, self.timeout)
            except Exception as exc:  # noqa: BLE001
                if start == 0:
                    index.error = str(exc)
                    return index
                break

            if status != 200:
                if start == 0:
                    index.error = f"HTTP {status} from Zotero Local API"
                    return index
                break

            index.reachable = True
            items: list[dict[str, Any]] = json.loads(body.decode("utf-8"))
            if not items:
                break

            for entry in items:
                key = str(entry.get("key") or "")
                data = entry.get("data") or {}
                item_type = str(data.get("itemType") or "")
                index.item_count += 1

                if item_type == "attachment":
                    fname = str(data.get("filename") or data.get("title") or "").strip().lower()
                    if fname:
                        index.attachment_filenames.setdefault(fname, key)
                    continue

                doi = str(data.get("DOI") or "").strip().lower()
                if doi:
                    index.dois.setdefault(doi, key)

                title = str(data.get("title") or "").strip()
                norm = normalize_title(title)
                if norm:
                    index.titles.setdefault(norm, key)
                    date_str = str(data.get("date") or "")
                    year = date_str[:4] if len(date_str) >= 4 and date_str[:4].isdigit() else ""
                    if year:
                        index.title_years.setdefault((norm, year), key)

            if len(items) < limit:
                break
            start += limit

        return index
