"""Read-only client for Zotero 7/8 built-in Local API (http://127.0.0.1:23119/api/)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from zotbatch.providers import HttpGetFn, default_http_get, normalize_title

# Absolute ceiling so a malformed or hostile response can never spin forever.
SAFETY_MAX_ITEMS = 100_000


@dataclass
class ExistingLibraryIndex:
    """Deduplication index built from Zotero's read-only Local API.

    'truncated' is part of the contract on purpose: a caller must be able to tell a
    complete scan from a capped one. Without it, duplicate detection degrades silently
    on exactly the large libraries that need it most.
    """

    reachable: bool = False
    dois: dict[str, str] = field(default_factory=dict)  # lower(doi) -> itemKey
    title_years: dict[tuple[str, str], str] = field(default_factory=dict)  # (norm_title, year) -> itemKey
    titles: dict[str, str] = field(default_factory=dict)  # norm_title -> itemKey
    attachment_filenames: dict[str, str] = field(default_factory=dict)  # lower(filename) -> itemKey
    item_count: int = 0
    pages_fetched: int = 0
    truncated: bool = False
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

    def _headers(self) -> dict[str, str]:
        return {"Zotero-API-Version": "3", "Accept": "application/json"}

    def ping_connector(self) -> bool:
        """Check whether Zotero desktop connector server is alive."""
        try:
            status, _ = self.http_get(f"{self.base_url}/connector/ping", {}, self.timeout)
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def probe(self) -> tuple[bool, str | None]:
        """Cheap reachability check that makes no claim about dedup completeness."""
        url = f"{self.base_url}/api/users/0/items?limit=1&start=0&format=json"
        try:
            status, _ = self.http_get(url, self._headers(), self.timeout)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        if status != 200:
            return False, f"HTTP {status} from Zotero Local API"
        return True, None

    def fetch_dedup_index(
        self,
        *,
        limit: int = 100,
        max_pages: int | None = None,
        max_items: int | None = None,
    ) -> ExistingLibraryIndex:
        """Page through the library until it is exhausted, and report every cap hit.

        'max_pages' / 'max_items' are deliberate escape hatches, not defaults: when a
        caller sets one, 'truncated' becomes 'True' so the plan cannot claim a
        complete duplicate check it did not perform.
        """
        index = ExistingLibraryIndex()
        cap = SAFETY_MAX_ITEMS if max_items is None else max_items
        start = 0
        page = 0

        while True:
            if max_pages is not None and page >= max_pages:
                index.truncated = True
                break
            if index.item_count >= cap:
                index.truncated = True
                break

            url = f"{self.base_url}/api/users/0/items?limit={limit}&start={start}&format=json"
            try:
                status, body = self.http_get(url, self._headers(), self.timeout)
            except Exception as exc:  # noqa: BLE001
                if page == 0:
                    index.error = str(exc)
                    return index
                index.truncated = True
                break

            if status != 200:
                if page == 0:
                    index.error = f"HTTP {status} from Zotero Local API"
                    return index
                index.truncated = True
                break

            index.reachable = True
            items: list[dict[str, Any]] = json.loads(body.decode("utf-8"))
            if not items:
                break

            page += 1
            index.pages_fetched = page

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
