"""Recursive directory scanner for PDF files with SHA-256 and collection mapping."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from zotbatch.models import ScanRecord
from zotbatch.pdf_extract import extract_identifiers, extract_pdf


def compute_sha256(path: Path, chunk_size: int = 65536) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def iter_pdf_files(root_dir: Path, *, recursive: bool = True) -> list[Path]:
    """Return sorted PDF file paths under root_dir (or single file if a PDF path is passed)."""
    if root_dir.is_file():
        return [root_dir] if root_dir.suffix.lower() == ".pdf" else []

    candidates: Iterable[Path] = root_dir.rglob("*") if recursive else root_dir.iterdir()
    pdfs = [p for p in candidates if p.is_file() and p.suffix.lower() == ".pdf"]
    return sorted(pdfs, key=lambda p: str(p).lower())


def derive_collection_path(
    pdf_path: Path,
    root_dir: Path,
    *,
    root_collection: str | None = None,
    preserve_folders: bool = True,
) -> list[str]:
    """Map relative subdirectories of a PDF into a nested Zotero collection path."""
    parts: list[str] = []
    if root_collection and root_collection.strip():
        parts.extend(seg.strip() for seg in root_collection.replace("\\", "/").split("/") if seg.strip())

    if preserve_folders and root_dir.is_dir():
        try:
            rel_parent = pdf_path.parent.relative_to(root_dir)
            for seg in rel_parent.parts:
                if seg and seg != ".":
                    parts.append(seg)
        except ValueError:
            pass
    return parts


def scan_directory(
    root_dir: Path,
    *,
    recursive: bool = True,
    root_collection: str | None = None,
    preserve_folders: bool = True,
    max_pages: int = 3,
    ocr_cmd: str | None = None,
) -> list[ScanRecord]:
    """Scan a directory (or single PDF) and return structured ScanRecords."""
    root = root_dir.resolve()
    pdf_files = iter_pdf_files(root, recursive=recursive)
    records: list[ScanRecord] = []

    for pdf_path in pdf_files:
        try:
            rel = str(pdf_path.relative_to(root)) if root.is_dir() else pdf_path.name
        except ValueError:
            rel = pdf_path.name

        rel_posix = rel.replace("\\", "/")
        size_bytes = pdf_path.stat().st_size
        sha256 = compute_sha256(pdf_path)
        collection_path = derive_collection_path(
            pdf_path,
            root,
            root_collection=root_collection,
            preserve_folders=preserve_folders,
        )

        extraction = extract_pdf(pdf_path, max_pages=max_pages, ocr_cmd=ocr_cmd)
        identifiers = extract_identifiers(
            extraction.text,
            file_name=pdf_path.name,
            embedded_title=extraction.embedded_title,
        )

        records.append(
            ScanRecord(
                file_path=str(pdf_path),
                relative_path=rel_posix,
                file_name=pdf_path.name,
                size_bytes=size_bytes,
                sha256=sha256,
                collection_path=collection_path,
                page_count=extraction.page_count,
                embedded_title=extraction.embedded_title,
                embedded_author=extraction.embedded_author,
                extracted_text=extraction.text,
                extractor_backend=extraction.backend,
                is_likely_scanned=extraction.is_likely_scanned,
                ocr_applied=extraction.ocr_applied,
                identifiers=identifiers,
                error=extraction.error,
            )
        )

    return records
