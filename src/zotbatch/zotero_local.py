"""Read-only client for Zotero 7+ built-in Local API (http://127.0.0.1:23119/api/).

Production hardening (0.1.5):
- Default timeout: 30.0s (configurable via `timeout` arg, `--timeout` CLI, or `ZOTBATCH_ZOTERO_TIMEOUT`).
- Default page limit: 50 items/page (more stable latency & lower memory peak on large libraries).
- Read-only GET retries: 1 automatic retry with backoff on transient timeout / transport / 5xx errors.
- Structured errors (`ZoteroLocalAPIError`): always carries `url`, `start`, `pages_fetched`,
  `elapsed`, `timeout`, `attempts`, `status_code`, and `cause` (never leaks bare `TimeoutError`).
- Progressive disclosure fetch:
  * `library health` / `library list` / `organize plan` call `fetch_library_snapshot(include_annotations=False)`,
    reading `/collections`, `/items/top`, and `/items?itemType=attachment` WITHOUT fetching PDF annotations.
  * `kb sync` calls `fetch_library_snapshot(include_annotations=True)`, fetching PDF annotations
    on demand per PDF attachment via `/items/<attachmentKey>/children`.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from zotbatch.identifiers import normalize_arxiv_id, normalize_doi
from zotbatch.providers import HttpGetFn, default_http_get, normalize_title

# Absolute ceiling so a malformed or hostile response can never spin forever.
SAFETY_MAX_ITEMS = 100_000
DEFAULT_LOCAL_TIMEOUT = 30.0
DEFAULT_PAGE_LIMIT = 50
DEFAULT_READ_RETRIES = 1
DEFAULT_RETRY_BACKOFF = 0.5

ARXIV_EXTRA_RE = re.compile(
    r"arXiv:\s*([0-9]{4}\.[0-9]{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")


def resolve_local_timeout(explicit_timeout: float | None = None) -> float:
    """Resolve Zotero Local API timeout: explicit arg > ZOTBATCH_ZOTERO_TIMEOUT > 30.0s."""
    if explicit_timeout is not None:
        if explicit_timeout <= 0:
            raise ValueError(f"timeout must be > 0, got {explicit_timeout}")
        return float(explicit_timeout)
    raw = os.environ.get("ZOTBATCH_ZOTERO_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid ZOTBATCH_ZOTERO_TIMEOUT={raw!r}: must be a positive number") from exc
        if val <= 0:
            raise ValueError(f"Invalid ZOTBATCH_ZOTERO_TIMEOUT={raw!r}: must be > 0")
        return val
    return DEFAULT_LOCAL_TIMEOUT


class ZoteroLocalAPIError(RuntimeError):
    """Structured diagnostic error for Zotero Local API failures (never leaks bare TimeoutError)."""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        start: int = 0,
        pages_fetched: int = 0,
        elapsed: float = 0.0,
        timeout: float = DEFAULT_LOCAL_TIMEOUT,
        attempts: int = 1,
        status_code: int | None = None,
        cause: str = "",
    ) -> None:
        self.url = url
        self.start = start
        self.pages_fetched = pages_fetched
        self.elapsed = round(elapsed, 3)
        self.timeout = timeout
        self.attempts = attempts
        self.status_code = status_code
        self.cause = cause
        detail = (
            f"{message} "
            f"[url={url} start={start} pages_fetched={pages_fetched} "
            f"elapsed={self.elapsed}s timeout={timeout}s attempts={attempts}"
            + (f" status={status_code}" if status_code is not None else "")
            + (f" cause={cause}" if cause else "")
            + "]"
        )
        super().__init__(detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "start": self.start,
            "pages_fetched": self.pages_fetched,
            "elapsed": self.elapsed,
            "timeout": self.timeout,
            "attempts": self.attempts,
            "status_code": self.status_code,
            "cause": self.cause,
            "message": str(self),
        }


@dataclass
class ExistingLibraryIndex:
    """Deduplication index built from Zotero's read-only Local API."""

    reachable: bool = False
    dois: dict[str, str] = field(default_factory=dict)  # lower(doi) -> itemKey
    arxiv_ids: dict[str, str] = field(default_factory=dict)  # lower(arxiv_id) -> itemKey
    title_years: dict[tuple[str, str], str] = field(default_factory=dict)  # (norm_title, year) -> itemKey
    titles: dict[str, str] = field(default_factory=dict)  # norm_title -> itemKey
    attachment_filenames: dict[str, str] = field(default_factory=dict)  # lower(filename) -> itemKey
    item_count: int = 0
    pages_fetched: int = 0
    truncated: bool = False
    error: str | None = None
    error_details: dict[str, Any] | None = None


@dataclass
class ZoteroCollection:
    """Single Zotero collection with resolved nested full_path."""

    key: str
    name: str
    parent_key: str | None = None
    full_path: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZoteroAnnotation:
    """PDF highlight/note annotation stored under a Zotero PDF attachment."""

    key: str
    parent_attachment_key: str
    annotation_type: str = "highlight"
    text: str = ""
    comment: str = ""
    page_label: str = ""
    color: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZoteroAttachment:
    """Attachment child item (PDF, snapshot, etc.) linked to a bibliographic item."""

    key: str
    parent_item_key: str
    title: str = ""
    filename: str = ""
    content_type: str = ""
    link_mode: str = ""
    path: str = ""

    @property
    def is_pdf(self) -> bool:
        return (
            self.content_type.lower() == "application/pdf"
            or self.filename.lower().endswith(".pdf")
            or self.path.lower().endswith(".pdf")
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZoteroLibraryItem:
    """Normalized top-level bibliographic record read from Zotero Local API."""

    key: str
    version: int = 0
    item_type: str = "journalArticle"
    title: str = ""
    creators: list[dict[str, str]] = field(default_factory=list)
    date: str = ""
    year: str = ""
    publication: str = ""
    doi: str = ""
    arxiv_id: str = ""
    url: str = ""
    abstract: str = ""
    language: str = ""
    tags: list[str] = field(default_factory=list)
    collection_keys: list[str] = field(default_factory=list)
    collection_paths: list[list[str]] = field(default_factory=list)
    attachments: list[ZoteroAttachment] = field(default_factory=list)
    annotations: list[ZoteroAnnotation] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def has_pdf(self) -> bool:
        return any(a.is_pdf for a in self.attachments)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZoteroLibrarySnapshot:
    """Full read-only snapshot of collections, items, attachments, and optional annotations."""

    reachable: bool = False
    truncated: bool = False
    annotations_loaded: bool = False
    raw_item_count: int = 0
    pages_fetched: int = 0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    collections: list[ZoteroCollection] = field(default_factory=list)
    items: list[ZoteroLibraryItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reachable": self.reachable,
            "truncated": self.truncated,
            "annotations_loaded": self.annotations_loaded,
            "raw_item_count": self.raw_item_count,
            "pages_fetched": self.pages_fetched,
            "error": self.error,
            "warnings": list(self.warnings),
            "collection_count": len(self.collections),
            "item_count": len(self.items),
            "collections": [c.to_dict() for c in self.collections],
            "items": [i.to_dict() for i in self.items],
        }


def _extract_year(date_str: str) -> str:
    m = YEAR_RE.search(date_str or "")
    return m.group(1) if m else ""


def _extract_arxiv_from_data(data: dict[str, Any]) -> str:
    extra = str(data.get("extra") or "")
    m = ARXIV_EXTRA_RE.search(extra)
    if m:
        return m.group(1).strip()
    url = str(data.get("url") or "")
    m_url = re.search(r"arxiv\.org/(?:abs|pdf)/([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)", url, re.IGNORECASE)
    return m_url.group(1).strip() if m_url else ""


def _resolve_collection_paths(raw_cols: list[ZoteroCollection]) -> list[ZoteroCollection]:
    by_key = {c.key: c for c in raw_cols}
    for col in raw_cols:
        chain: list[str] = []
        seen: set[str] = set()
        curr: ZoteroCollection | None = col
        while curr is not None and curr.key not in seen:
            seen.add(curr.key)
            chain.append(curr.name)
            curr = by_key.get(curr.parent_key) if curr.parent_key else None
        col.full_path = list(reversed(chain))
    return sorted(raw_cols, key=lambda c: "/".join(c.full_path).lower())


def compute_library_health(snapshot: ZoteroLibrarySnapshot) -> dict[str, Any]:
    """Read-only taxonomy health report — flags hygiene issues without fetching annotations or mutating Zotero."""
    if not snapshot.reachable:
        raise ZoteroLocalAPIError(snapshot.error or "Zotero Local API snapshot is not reachable")

    uncollected = [
        {"key": it.key, "title": it.title, "year": it.year}
        for it in snapshot.items
        if not it.collection_keys
    ]

    used_col_keys: set[str] = set()
    parent_col_keys: set[str] = set()
    for it in snapshot.items:
        used_col_keys.update(it.collection_keys)
    for col in snapshot.collections:
        if col.parent_key:
            parent_col_keys.add(col.parent_key)

    empty_collections = [
        {"key": c.key, "path": "/".join(c.full_path)}
        for c in snapshot.collections
        if c.key not in used_col_keys and c.key not in parent_col_keys
    ]

    tag_counts: dict[str, int] = {}
    for it in snapshot.items:
        for tag in it.tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
    singleton_tags = sorted(t for t, cnt in tag_counts.items() if cnt == 1)
    top_tags = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]

    by_norm_title: dict[str, list[ZoteroLibraryItem]] = {}
    for it in snapshot.items:
        norm = normalize_title(it.title)
        if len(norm) >= 6:
            by_norm_title.setdefault(norm, []).append(it)

    possible_duplicates: list[dict[str, Any]] = []
    for norm, group in by_norm_title.items():
        if len(group) < 2:
            continue
        possible_duplicates.append(
            {
                "normalized_title": norm,
                "items": [
                    {"key": i.key, "title": i.title, "year": i.year, "doi": i.doi, "arxiv_id": i.arxiv_id}
                    for i in group
                ],
            }
        )

    missing_pdf = [
        {
            "key": it.key,
            "title": it.title,
            "year": it.year,
            "doi": it.doi,
            "tagged_needs_pdf": "zotbatch:needs-pdf" in it.tags,
        }
        for it in snapshot.items
        if not it.has_pdf or "zotbatch:needs-pdf" in it.tags
    ]

    return {
        "read_only": True,
        "truncated": snapshot.truncated,
        "annotations_loaded": snapshot.annotations_loaded,
        "warnings": list(snapshot.warnings),
        "summary": {
            "total_items": len(snapshot.items),
            "total_collections": len(snapshot.collections),
            "total_unique_tags": len(tag_counts),
            "singleton_tag_count": len(singleton_tags),
            "uncollected_count": len(uncollected),
            "empty_collection_count": len(empty_collections),
            "possible_duplicate_groups": len(possible_duplicates),
            "missing_pdf_count": len(missing_pdf),
        },
        "uncollected_items": uncollected,
        "empty_collections": empty_collections,
        "singleton_tags": singleton_tags,
        "top_tags": [{"tag": t, "count": c} for t, c in top_tags],
        "possible_duplicates": possible_duplicates,
        "missing_pdf_items": missing_pdf,
    }


def _is_retryable_exception(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= int(exc.code) < 600
    return isinstance(exc, (TimeoutError, urllib.error.URLError, OSError))


class ZoteroLocalClient:
    """Interact with Zotero 7+ local HTTP server for health checks, dedup, and read-only inspection."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float | None = None,
        retries: int = DEFAULT_READ_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        http_get: HttpGetFn = default_http_get,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        raw_url = base_url or os.environ.get("ZOTBATCH_ZOTERO_LOCAL_URL", "http://127.0.0.1:23119")
        self.base_url = raw_url.rstrip("/")
        self.timeout = resolve_local_timeout(timeout)
        self.retries = max(0, int(retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self.http_get = http_get
        self._annotation_fetch_truncated = False
        self.sleep_fn = sleep_fn

    def _headers(self) -> dict[str, str]:
        return {"Zotero-API-Version": "3", "Accept": "application/json"}

    def _get_json_list(
        self,
        url: str,
        *,
        start: int = 0,
        pages_fetched: int = 0,
    ) -> list[dict[str, Any]]:
        """Read-only GET with 1 retry + backoff on transient failures and structured diagnostic errors."""
        t0 = time.monotonic()
        max_attempts = self.retries + 1
        last_status: int | None = None
        last_cause = ""

        for attempt in range(1, max_attempts + 1):
            try:
                status, body = self.http_get(url, self._headers(), self.timeout)
            except Exception as exc:  # noqa: BLE001
                last_cause = f"{type(exc).__name__}: {exc}"
                if isinstance(exc, urllib.error.HTTPError):
                    last_status = int(exc.code)
                if attempt < max_attempts and _is_retryable_exception(exc):
                    if self.retry_backoff > 0:
                        self.sleep_fn(self.retry_backoff * attempt)
                    continue
                raise ZoteroLocalAPIError(
                    "Zotero Local API request failed",
                    url=url,
                    start=start,
                    pages_fetched=pages_fetched,
                    elapsed=time.monotonic() - t0,
                    timeout=self.timeout,
                    attempts=attempt,
                    status_code=last_status,
                    cause=last_cause,
                ) from exc

            last_status = status
            if status != 200:
                last_cause = f"HTTP {status}"
                if attempt < max_attempts and 500 <= status < 600:
                    if self.retry_backoff > 0:
                        self.sleep_fn(self.retry_backoff * attempt)
                    continue
                raise ZoteroLocalAPIError(
                    f"Zotero Local API returned HTTP {status}",
                    url=url,
                    start=start,
                    pages_fetched=pages_fetched,
                    elapsed=time.monotonic() - t0,
                    timeout=self.timeout,
                    attempts=attempt,
                    status_code=status,
                    cause=last_cause,
                )

            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise ZoteroLocalAPIError(
                    "Malformed JSON from Zotero Local API",
                    url=url,
                    start=start,
                    pages_fetched=pages_fetched,
                    elapsed=time.monotonic() - t0,
                    timeout=self.timeout,
                    attempts=attempt,
                    status_code=status,
                    cause=f"{type(exc).__name__}: {exc}",
                ) from exc

            if not isinstance(parsed, list):
                raise ZoteroLocalAPIError(
                    f"Expected JSON list from Zotero Local API, got {type(parsed).__name__}",
                    url=url,
                    start=start,
                    pages_fetched=pages_fetched,
                    elapsed=time.monotonic() - t0,
                    timeout=self.timeout,
                    attempts=attempt,
                    status_code=status,
                    cause=f"UnexpectedType: {type(parsed).__name__}",
                )
            return parsed

        raise ZoteroLocalAPIError(
            "Zotero Local API request exhausted retries",
            url=url,
            start=start,
            pages_fetched=pages_fetched,
            elapsed=time.monotonic() - t0,
            timeout=self.timeout,
            attempts=max_attempts,
            status_code=last_status,
            cause=last_cause,
        )

    def ping_connector(self) -> bool:
        """Check whether Zotero desktop connector server is alive."""
        try:
            status, _ = self.http_get(f"{self.base_url}/connector/ping", {}, self.timeout)
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def probe(self) -> tuple[bool, str | None]:
        """Cheap reachability check that makes no claim about dedup completeness."""
        url = f"{self.base_url}/api/users/0/items/top?limit=1&start=0&format=json"
        try:
            self._get_json_list(url, start=0, pages_fetched=0)
            return True, None
        except ZoteroLocalAPIError as exc:
            return False, str(exc)

    def fetch_collections(
        self,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        max_pages: int | None = None,
    ) -> tuple[list[ZoteroCollection], bool]:
        """Paginate `/api/users/0/collections` and resolve nested paths."""
        cols: list[ZoteroCollection] = []
        start = 0
        page = 0
        truncated = False

        while True:
            if max_pages is not None and page >= max_pages:
                truncated = True
                break
            url = f"{self.base_url}/api/users/0/collections?limit={limit}&start={start}&format=json"
            batch = self._get_json_list(url, start=start, pages_fetched=page)
            if not batch:
                break
            page += 1
            for entry in batch:
                if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
                    raise ZoteroLocalAPIError(
                        "Malformed collection record in Zotero Local API response",
                        url=url,
                        start=start,
                        pages_fetched=page,
                        timeout=self.timeout,
                    )
                data = entry["data"]
                key = str(entry.get("key") or data.get("key") or "").strip()
                name = str(data.get("name") or "").strip()
                if not key or not name:
                    raise ZoteroLocalAPIError(
                        "Collection record missing required 'key' or 'name'",
                        url=url,
                        start=start,
                        pages_fetched=page,
                        timeout=self.timeout,
                    )
                parent_raw = data.get("parentCollection")
                parent_key = str(parent_raw).strip() if isinstance(parent_raw, str) and parent_raw.strip() else None
                cols.append(ZoteroCollection(key=key, name=name, parent_key=parent_key))
            if len(batch) < limit:
                break
            start += limit

        return _resolve_collection_paths(cols), truncated

    def _paginate_endpoint(
        self,
        endpoint: str,
        *,
        limit: int,
        max_pages: int | None,
        cap: int,
        extra_query: str = "",
    ) -> tuple[list[dict[str, Any]], int, bool]:
        entries: list[dict[str, Any]] = []
        start = 0
        page = 0
        truncated = False
        prefix = f"{extra_query}&" if extra_query else ""

        while True:
            if max_pages is not None and page >= max_pages:
                truncated = True
                break
            if len(entries) >= cap:
                truncated = True
                break
            url = f"{self.base_url}{endpoint}?{prefix}limit={limit}&start={start}&format=json"
            batch = self._get_json_list(url, start=start, pages_fetched=page)
            if not batch:
                break
            page += 1
            for entry in batch:
                if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
                    raise ZoteroLocalAPIError(
                        "Malformed item record in Zotero Local API response",
                        url=url,
                        start=start,
                        pages_fetched=page,
                        timeout=self.timeout,
                    )
                entries.append(entry)
                if len(entries) >= cap:
                    truncated = True
                    break
            if truncated or len(batch) < limit:
                break
            start += limit

        return entries, page, truncated

    def fetch_item_annotations(
        self,
        attachment_key: str,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        max_pages: int | None = None,
    ) -> list[ZoteroAnnotation]:
        """Fetch PDF annotations on demand for a single PDF attachment via `/items/{key}/children`."""
        if not attachment_key.strip():
            return []
        entries, _, truncated = self._paginate_endpoint(
            f"/api/users/0/items/{attachment_key}/children",
            limit=limit,
            max_pages=max_pages,
            cap=SAFETY_MAX_ITEMS,
        )
        self._annotation_fetch_truncated = self._annotation_fetch_truncated or truncated
        anns: list[ZoteroAnnotation] = []
        seen_keys: set[str] = set()
        for entry in entries:
            data = entry["data"]
            if str(data.get("itemType") or "") != "annotation":
                continue
            key = str(entry.get("key") or data.get("key") or "").strip()
            if key and key in seen_keys:
                continue
            if key:
                seen_keys.add(key)
            parent_att = str(data.get("parentItem") or attachment_key).strip()
            if parent_att != attachment_key:
                continue
            anns.append(
                ZoteroAnnotation(
                    key=key,
                    parent_attachment_key=parent_att,
                    annotation_type=str(data.get("annotationType") or "highlight"),
                    text=str(data.get("annotationText") or ""),
                    comment=str(data.get("annotationComment") or ""),
                    page_label=str(data.get("annotationPageLabel") or ""),
                    color=str(data.get("annotationColor") or ""),
                )
            )
        return anns

    def fetch_library_snapshot(
        self,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        max_pages: int | None = None,
        max_items: int | None = None,
        include_annotations: bool = False,
    ) -> ZoteroLibrarySnapshot:
        """Read collections, top-level items, and attachments; fetch PDF annotations ONLY when requested.

        Architecture note:
        - `include_annotations=False` (default — used by `library health`, `library list`, `organize plan`):
          reads `/collections`, `/items/top`, and `/items?itemType=attachment` without touching annotations.
        - `include_annotations=True` (used by `kb sync` — progressive disclosure):
          fetches annotations on demand per PDF attachment via `/items/{attachmentKey}/children`.
        """
        self._annotation_fetch_truncated = False
        cols, cols_truncated = self.fetch_collections(limit=limit, max_pages=max_pages)
        col_path_by_key = {c.key: list(c.full_path) for c in cols}

        cap = SAFETY_MAX_ITEMS if max_items is None else max_items
        top_entries, top_pages, top_trunc = self._paginate_endpoint(
            "/api/users/0/items/top",
            limit=limit,
            max_pages=max_pages,
            cap=cap,
        )
        att_entries, att_pages, att_trunc = self._paginate_endpoint(
            "/api/users/0/items",
            limit=limit,
            max_pages=max_pages,
            cap=cap,
            extra_query="itemType=attachment",
        )

        # Deduplicate raw entries by key (handles mocks returning identical payloads for /items/top & /items)
        raw_by_key: dict[str, dict[str, Any]] = {}
        raw_no_key: list[dict[str, Any]] = []
        for entry in (*top_entries, *att_entries):
            data = entry["data"]
            k = str(entry.get("key") or data.get("key") or "").strip()
            if k:
                raw_by_key.setdefault(k, entry)
            else:
                raw_no_key.append(entry)
        combined_raw = [*raw_by_key.values(), *raw_no_key]

        items_by_key: dict[str, ZoteroLibraryItem] = {}
        attachments_by_key: dict[str, ZoteroAttachment] = {}
        inline_annotations: list[ZoteroAnnotation] = []
        raw_notes: list[tuple[str, str]] = []

        for entry in combined_raw:
            data = entry["data"]
            key = str(entry.get("key") or data.get("key") or "").strip()
            version = int(entry.get("version") or data.get("version") or 0)
            item_type = str(data.get("itemType") or "")

            if item_type == "attachment":
                parent = str(data.get("parentItem") or "").strip()
                attachments_by_key[key] = ZoteroAttachment(
                    key=key,
                    parent_item_key=parent,
                    title=str(data.get("title") or ""),
                    filename=str(data.get("filename") or ""),
                    content_type=str(data.get("contentType") or ""),
                    link_mode=str(data.get("linkMode") or ""),
                    path=str(data.get("path") or ""),
                )
                continue

            if item_type == "annotation":
                if include_annotations:
                    parent_att = str(data.get("parentItem") or "").strip()
                    inline_annotations.append(
                        ZoteroAnnotation(
                            key=key,
                            parent_attachment_key=parent_att,
                            annotation_type=str(data.get("annotationType") or "highlight"),
                            text=str(data.get("annotationText") or ""),
                            comment=str(data.get("annotationComment") or ""),
                            page_label=str(data.get("annotationPageLabel") or ""),
                            color=str(data.get("annotationColor") or ""),
                        )
                    )
                continue

            if item_type == "note":
                parent = str(data.get("parentItem") or "").strip()
                note_html = str(data.get("note") or "").strip()
                if parent and note_html:
                    raw_notes.append((parent, note_html))
                continue

            col_keys = [str(ck) for ck in (data.get("collections") or []) if ck]
            col_paths = [col_path_by_key[ck] for ck in col_keys if ck in col_path_by_key]
            tags = [
                str(t.get("tag") or "").strip()
                for t in (data.get("tags") or [])
                if isinstance(t, dict) and t.get("tag")
            ]
            date_str = str(data.get("date") or "")
            publication = str(
                data.get("publicationTitle")
                or data.get("proceedingsTitle")
                or data.get("university")
                or data.get("institution")
                or data.get("publisher")
                or ""
            )

            lib_item = ZoteroLibraryItem(
                key=key,
                version=version,
                item_type=item_type or "journalArticle",
                title=str(data.get("title") or "").strip(),
                creators=[c for c in (data.get("creators") or []) if isinstance(c, dict)],
                date=date_str,
                year=_extract_year(date_str),
                publication=publication.strip(),
                doi=str(data.get("DOI") or "").strip(),
                arxiv_id=_extract_arxiv_from_data(data),
                url=str(data.get("url") or "").strip(),
                abstract=str(data.get("abstractNote") or "").strip(),
                language=str(data.get("language") or "").strip(),
                tags=tags,
                collection_keys=col_keys,
                collection_paths=col_paths,
            )
            items_by_key[key or f"__missing_{len(items_by_key)}"] = lib_item

        for att in attachments_by_key.values():
            if att.parent_item_key and att.parent_item_key in items_by_key:
                items_by_key[att.parent_item_key].attachments.append(att)

        for parent_key, note_body in raw_notes:
            if parent_key in items_by_key:
                items_by_key[parent_key].notes.append(note_body)

        warnings: list[str] = []
        if include_annotations:
            # Fetch annotations on demand per PDF attachment (progressive disclosure)
            seen_ann_keys: set[str] = set()
            for item in items_by_key.values():
                for att in item.attachments:
                    if not att.is_pdf or not att.key:
                        continue
                    fetched_anns = self.fetch_item_annotations(att.key, limit=limit, max_pages=max_pages)
                    for ann in fetched_anns:
                        if ann.key and ann.key in seen_ann_keys:
                            continue
                        if ann.key:
                            seen_ann_keys.add(ann.key)
                        item.annotations.append(ann)

            # Merge any inline annotations returned by simplified single-endpoint mocks
            for ann in inline_annotations:
                if ann.key and ann.key in seen_ann_keys:
                    continue
                att_obj = attachments_by_key.get(ann.parent_attachment_key)
                if att_obj and att_obj.parent_item_key in items_by_key:
                    if ann.key:
                        seen_ann_keys.add(ann.key)
                    items_by_key[att_obj.parent_item_key].annotations.append(ann)

        truncated = cols_truncated or top_trunc or att_trunc or self._annotation_fetch_truncated
        if truncated:
            warnings.append(
                f"Zotero Local API read was truncated after {len(combined_raw)} raw items"
                f"{' or annotation pages' if self._annotation_fetch_truncated else ''}; "
                "results may be incomplete."
            )

        return ZoteroLibrarySnapshot(
            reachable=True,
            truncated=truncated,
            annotations_loaded=include_annotations,
            raw_item_count=len(combined_raw),
            pages_fetched=top_pages + att_pages,
            warnings=warnings,
            collections=cols,
            items=list(items_by_key.values()),
        )

    @staticmethod
    def query_items(
        snapshot: ZoteroLibrarySnapshot,
        *,
        query: str | None = None,
        collection: str | None = None,
        tag: str | None = None,
        item_type: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> list[ZoteroLibraryItem]:
        """Filter items from an in-memory ZoteroLibrarySnapshot."""
        q = (query or "").strip().lower()
        c_filter = (collection or "").strip().lower()
        t_filter = (tag or "").strip().lower()
        type_filter = (item_type or "").strip().lower()

        matched: list[ZoteroLibraryItem] = []
        for item in snapshot.items:
            if type_filter and item.item_type.lower() != type_filter:
                continue
            if t_filter and not any(t.lower() == t_filter for t in item.tags):
                continue
            if c_filter:
                path_strs = ["/".join(p).lower() for p in item.collection_paths]
                if c_filter not in {k.lower() for k in item.collection_keys} and not any(
                    c_filter in ps for ps in path_strs
                ):
                    continue
            if q:
                haystack = " ".join(
                    [
                        item.title,
                        item.abstract,
                        item.doi,
                        item.arxiv_id,
                        item.publication,
                        " ".join(item.tags),
                        " ".join(a.text + " " + a.comment for a in item.annotations),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            matched.append(item)
            if len(matched) >= limit:
                break
        return matched

    def fetch_dedup_index(
        self,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        max_pages: int | None = None,
        max_items: int | None = None,
    ) -> ExistingLibraryIndex:
        """Page through the library until it is exhausted, with retry + structured error diagnostics."""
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
                items = self._get_json_list(url, start=start, pages_fetched=page)
            except ZoteroLocalAPIError as exc:
                if page == 0:
                    index.error = str(exc)
                    index.error_details = exc.to_dict()
                    return index
                index.truncated = True
                index.error = str(exc)
                index.error_details = exc.to_dict()
                break

            index.reachable = True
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

                doi = normalize_doi(str(data.get("DOI") or ""))
                if doi:
                    index.dois.setdefault(doi, key)

                arxiv_id = normalize_arxiv_id(_extract_arxiv_from_data(data))
                if arxiv_id:
                    index.arxiv_ids.setdefault(arxiv_id, key)

                title = str(data.get("title") or "").strip()
                norm = normalize_title(title)
                if norm:
                    index.titles.setdefault(norm, key)
                    date_str = str(data.get("date") or "")
                    year = _extract_year(date_str)
                    if year:
                        index.title_years.setdefault((norm, year), key)

            if len(items) < limit:
                break
            start += limit

        return index
