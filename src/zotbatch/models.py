"""Core data models and JSON schema helpers for zotbatch."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

SCHEMA_VERSION = "1.0"

AttachmentMode = Literal["stored", "linked"]
PlanAction = Literal["create", "skip_duplicate", "needs_review", "failed"]
ImportStatus = Literal["created", "skipped", "needs_review", "failed", "dry_run"]


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Author:
    """Structured author record compatible with Zotero creators."""

    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    creator_type: str = "author"

    def to_zotero_creator(self) -> dict[str, str]:
        if self.last_name or self.first_name:
            return {
                "creatorType": self.creator_type,
                "firstName": self.first_name,
                "lastName": self.last_name,
            }
        return {
            "creatorType": self.creator_type,
            "name": self.full_name,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Author:
        return cls(
            first_name=str(data.get("first_name", "") or ""),
            last_name=str(data.get("last_name", "") or ""),
            full_name=str(data.get("full_name", "") or ""),
            creator_type=str(data.get("creator_type", "author") or "author"),
        )


@dataclass
class IdentifierHints:
    """Identifiers extracted from PDF text, embedded metadata, or filename."""

    doi: str | None = None
    arxiv_id: str | None = None
    pmid: str | None = None
    isbn: str | None = None
    cnki_hint: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IdentifierHints:
        return cls(
            doi=data.get("doi"),
            arxiv_id=data.get("arxiv_id"),
            pmid=data.get("pmid"),
            isbn=data.get("isbn"),
            cnki_hint=bool(data.get("cnki_hint", False)),
        )


@dataclass
class ScanRecord:
    """Single PDF discovered during recursive directory scanning."""

    file_path: str
    relative_path: str
    file_name: str
    size_bytes: int
    sha256: str
    collection_path: list[str] = field(default_factory=list)
    page_count: int = 0
    embedded_title: str = ""
    embedded_author: str = ""
    extracted_text: str = ""
    extractor_backend: str = ""
    is_likely_scanned: bool = False
    ocr_applied: bool = False
    identifiers: IdentifierHints = field(default_factory=IdentifierHints)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanRecord:
        return cls(
            file_path=data["file_path"],
            relative_path=data["relative_path"],
            file_name=data["file_name"],
            size_bytes=int(data["size_bytes"]),
            sha256=data["sha256"],
            collection_path=list(data.get("collection_path", [])),
            page_count=int(data.get("page_count", 0)),
            embedded_title=str(data.get("embedded_title", "")),
            embedded_author=str(data.get("embedded_author", "")),
            extracted_text=str(data.get("extracted_text", "")),
            extractor_backend=str(data.get("extractor_backend", "")),
            is_likely_scanned=bool(data.get("is_likely_scanned", False)),
            ocr_applied=bool(data.get("ocr_applied", False)),
            identifiers=IdentifierHints.from_dict(data.get("identifiers", {})),
            error=data.get("error"),
        )


@dataclass
class MetadataRecord:
    """Resolved bibliographic metadata for a single PDF."""

    title: str
    item_type: str = "journalArticle"
    authors: list[Author] = field(default_factory=list)
    year: str = ""
    publication: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    doi: str = ""
    arxiv_id: str = ""
    pmid: str = ""
    isbn: str = ""
    url: str = ""
    abstract: str = ""
    language: str = ""
    tags: list[str] = field(default_factory=list)
    source: str = "heuristic"
    confidence: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_zotero_item(self, extra_tags: list[str] | None = None) -> dict[str, Any]:
        """Convert to a Zotero-compatible item JSON object."""
        item: dict[str, Any] = {
            "itemType": self.item_type or "journalArticle",
            "title": self.title,
            "creators": [a.to_zotero_creator() for a in self.authors if a.full_name or a.last_name],
        }
        if self.year:
            item["date"] = self.year
        if self.publication:
            if self.item_type == "conferencePaper":
                item["proceedingsTitle"] = self.publication
            elif self.item_type == "thesis":
                item["university"] = self.publication
            elif self.item_type == "report":
                item["institution"] = self.publication
            elif self.item_type == "book":
                item["publisher"] = self.publication
            else:
                item["publicationTitle"] = self.publication
        if self.volume and self.item_type in {"journalArticle", "conferencePaper", "book"}:
            item["volume"] = self.volume
        if self.issue and self.item_type == "journalArticle":
            item["issue"] = self.issue
        if self.pages and self.item_type in {"journalArticle", "conferencePaper", "bookSection"}:
            item["pages"] = self.pages
        if self.doi and self.item_type in {"journalArticle", "conferencePaper", "preprint"}:
            item["DOI"] = self.doi
        if self.isbn and self.item_type in {"book", "bookSection"}:
            item["ISBN"] = self.isbn
        if self.url:
            item["url"] = self.url
        if self.abstract:
            item["abstractNote"] = self.abstract
        if self.language:
            item["language"] = self.language

        extra_lines: list[str] = []
        if self.arxiv_id:
            extra_lines.append(f"arXiv: {self.arxiv_id}")
        if self.pmid:
            extra_lines.append(f"PMID: {self.pmid}")
        if self.doi and "DOI" not in item:
            extra_lines.append(f"DOI: {self.doi}")
        if extra_lines:
            item["extra"] = "\n".join(extra_lines)

        merged_tags = list(dict.fromkeys([*self.tags, *(extra_tags or [])]))
        if merged_tags:
            item["tags"] = [{"tag": t} for t in merged_tags]
        return item

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetadataRecord:
        return cls(
            title=str(data.get("title", "")),
            item_type=str(data.get("item_type", "journalArticle")),
            authors=[Author.from_dict(a) for a in data.get("authors", [])],
            year=str(data.get("year", "")),
            publication=str(data.get("publication", "")),
            volume=str(data.get("volume", "")),
            issue=str(data.get("issue", "")),
            pages=str(data.get("pages", "")),
            doi=str(data.get("doi", "")),
            arxiv_id=str(data.get("arxiv_id", "")),
            pmid=str(data.get("pmid", "")),
            isbn=str(data.get("isbn", "")),
            url=str(data.get("url", "")),
            abstract=str(data.get("abstract", "")),
            language=str(data.get("language", "")),
            tags=list(data.get("tags", [])),
            source=str(data.get("source", "heuristic")),
            confidence=float(data.get("confidence", 0.0)),
            notes=list(data.get("notes", [])),
        )


@dataclass
class ResolvedEntry:
    """Pair of scanned PDF record and its resolved bibliographic metadata."""

    scan: ScanRecord
    metadata: MetadataRecord

    def to_dict(self) -> dict[str, Any]:
        return {
            "scan": self.scan.to_dict(),
            "metadata": self.metadata.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResolvedEntry:
        return cls(
            scan=ScanRecord.from_dict(data["scan"]),
            metadata=MetadataRecord.from_dict(data["metadata"]),
        )


@dataclass
class PlanItem:
    """Actionable item inside a dry-run ImportPlan."""

    item_id: str
    file_path: str
    relative_path: str
    sha256: str
    action: PlanAction
    reason: str
    collection_path: list[str]
    attachment_mode: AttachmentMode
    metadata: MetadataRecord
    duplicate_of: str | None = None
    is_likely_scanned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanItem:
        return cls(
            item_id=data["item_id"],
            file_path=data["file_path"],
            relative_path=data["relative_path"],
            sha256=data["sha256"],
            action=data["action"],
            reason=data["reason"],
            collection_path=list(data.get("collection_path", [])),
            attachment_mode=data.get("attachment_mode", "stored"),
            metadata=MetadataRecord.from_dict(data["metadata"]),
            duplicate_of=data.get("duplicate_of"),
            is_likely_scanned=bool(data.get("is_likely_scanned", False)),
        )


@dataclass
class ImportPlan:
    """Deterministic pre-flight import plan produced by `zotbatch plan`."""

    batch_id: str
    created_at: str
    root_dir: str
    attachment_mode: AttachmentMode
    root_collection: str | None
    min_confidence: float
    zotero_checked: bool
    zotero_indexed_items: int = 0
    zotero_index_truncated: bool = False
    dedup_warnings: list[str] = field(default_factory=list)
    items: list[PlanItem] = field(default_factory=list)
    schema_version: str = SCHEMA_VERSION

    def summary(self) -> dict[str, int]:
        counts = {"total": len(self.items), "create": 0, "skip_duplicate": 0, "needs_review": 0, "failed": 0}
        for item in self.items:
            counts[item.action] = counts.get(item.action, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "batch_id": self.batch_id,
            "created_at": self.created_at,
            "root_dir": self.root_dir,
            "attachment_mode": self.attachment_mode,
            "root_collection": self.root_collection,
            "min_confidence": self.min_confidence,
            "zotero_checked": self.zotero_checked,
            "zotero_indexed_items": self.zotero_indexed_items,
            "zotero_index_truncated": self.zotero_index_truncated,
            "dedup_warnings": self.dedup_warnings,
            "summary": self.summary(),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImportPlan:
        return cls(
            batch_id=data["batch_id"],
            created_at=data["created_at"],
            root_dir=data.get("root_dir", ""),
            attachment_mode=data.get("attachment_mode", "stored"),
            root_collection=data.get("root_collection"),
            min_confidence=float(data.get("min_confidence", 0.45)),
            zotero_checked=bool(data.get("zotero_checked", False)),
            zotero_indexed_items=int(data.get("zotero_indexed_items", 0) or 0),
            zotero_index_truncated=bool(data.get("zotero_index_truncated", False)),
            dedup_warnings=[str(w) for w in data.get("dedup_warnings", [])],
            items=[PlanItem.from_dict(i) for i in data.get("items", [])],
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
        )


@dataclass
class ImportItemResult:
    """Execution outcome for a single PlanItem."""

    item_id: str
    file_path: str
    title: str
    status: ImportStatus
    backend: str
    collection_path: list[str] = field(default_factory=list)
    attachment_mode: AttachmentMode = "stored"
    zotero_item_key: str | None = None
    zotero_attachment_key: str | None = None
    reason: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImportItemResult:
        return cls(
            item_id=data["item_id"],
            file_path=data["file_path"],
            title=data.get("title", ""),
            status=data["status"],
            backend=data.get("backend", ""),
            collection_path=list(data.get("collection_path", [])),
            attachment_mode=data.get("attachment_mode", "stored"),
            zotero_item_key=data.get("zotero_item_key"),
            zotero_attachment_key=data.get("zotero_attachment_key"),
            reason=str(data.get("reason", "")),
            error=data.get("error"),
        )


@dataclass
class ImportRunReport:
    """Final structured report produced by `zotbatch import` or `zotbatch run`."""

    batch_id: str
    backend: str
    dry_run: bool
    started_at: str
    finished_at: str
    attachment_mode: AttachmentMode
    batch_tag: str
    results: list[ImportItemResult] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def summary(self) -> dict[str, int]:
        counts = {"total": len(self.results), "created": 0, "skipped": 0, "needs_review": 0, "failed": 0, "dry_run": 0}
        for r in self.results:
            counts[r.status] = counts.get(r.status, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "batch_id": self.batch_id,
            "backend": self.backend,
            "dry_run": self.dry_run,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "attachment_mode": self.attachment_mode,
            "batch_tag": self.batch_tag,
            "summary": self.summary(),
            "artifacts": self.artifacts,
            "results": [r.to_dict() for r in self.results],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImportRunReport:
        return cls(
            batch_id=data["batch_id"],
            backend=data.get("backend", ""),
            dry_run=bool(data.get("dry_run", False)),
            started_at=data.get("started_at", ""),
            finished_at=data.get("finished_at", ""),
            attachment_mode=data.get("attachment_mode", "stored"),
            batch_tag=data.get("batch_tag", ""),
            results=[ImportItemResult.from_dict(r) for r in data.get("results", [])],
            artifacts=dict(data.get("artifacts", {})),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
        )
