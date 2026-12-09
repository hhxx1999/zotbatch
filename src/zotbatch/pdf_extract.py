"""PDF text, embedded metadata, identifier extraction, and optional OCR hook."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from zotbatch.models import IdentifierHints

# Standard identifier regexes tuned to avoid trailing punctuation artifacts.
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.IGNORECASE)
ARXIV_RE = re.compile(
    r"(?:arXiv[:\s]*)(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)",
    re.IGNORECASE,
)
PMID_RE = re.compile(r"\bPMID[:\s]+(\d{6,9})\b", re.IGNORECASE)
ISBN_RE = re.compile(
    r"\bISBN(?:-1[03])?[:\s]*((?:97[89][-\s]?)?\d{1,5}[-\s]?\d{1,7}[-\s]?\d{1,7}[-\s]?[\dXx])\b",
    re.IGNORECASE,
)
CNKI_MARKERS = (
    "中国知网",
    "CNKI",
    "中图分类号",
    "文献标志码",
    "硕士学位论文",
    "博士学位论文",
    "中国学术期刊",
    "万方数据",
    "维普",
)


@dataclass
class PdfExtraction:
    """Raw extracted content from the leading pages of a PDF."""

    page_count: int = 0
    embedded_title: str = ""
    embedded_author: str = ""
    text: str = ""
    backend: str = "none"
    is_likely_scanned: bool = False
    ocr_applied: bool = False
    error: str | None = None


def _clean_doi(raw: str) -> str:
    cleaned = raw.strip().rstrip(".,;)]}>\"'")
    # Balance unmatched closing parenthesis if needed
    while cleaned.endswith(")") and cleaned.count("(") < cleaned.count(")"):
        cleaned = cleaned[:-1]
    return cleaned


def extract_identifiers(text: str, file_name: str = "", embedded_title: str = "") -> IdentifierHints:
    """Extract DOI, arXiv ID, PMID, ISBN, and Chinese academic hints."""
    combined = "\n".join(p for p in (text, embedded_title, file_name) if p)

    doi: str | None = None
    doi_match = DOI_RE.search(combined)
    if doi_match:
        doi = _clean_doi(doi_match.group(1))

    arxiv_id: str | None = None
    arxiv_match = ARXIV_RE.search(combined)
    if arxiv_match:
        arxiv_id = arxiv_match.group(1).strip()
    elif re.search(r"(?:^|[^0-9])(\d{4}\.\d{4,5})(?:v\d+)?\.pdf$", file_name, re.IGNORECASE):
        m = re.search(r"(\d{4}\.\d{4,5}(?:v\d+)?)", file_name, re.IGNORECASE)
        if m:
            arxiv_id = m.group(1)

    pmid: str | None = None
    pmid_match = PMID_RE.search(combined)
    if pmid_match:
        pmid = pmid_match.group(1)

    isbn: str | None = None
    isbn_match = ISBN_RE.search(combined)
    if isbn_match:
        isbn = re.sub(r"[-\s]", "", isbn_match.group(1)).upper()

    cnki_hint = any(marker in combined for marker in CNKI_MARKERS)
    return IdentifierHints(
        doi=doi,
        arxiv_id=arxiv_id,
        pmid=pmid,
        isbn=isbn,
        cnki_hint=cnki_hint,
    )


def _extract_with_pymupdf(pdf_path: Path, max_pages: int) -> PdfExtraction:
    import fitz  # type: ignore[import-not-found]

    with fitz.open(str(pdf_path)) as doc:
        page_count = len(doc)
        meta = doc.metadata or {}
        chunks: list[str] = []
        for idx in range(min(page_count, max_pages)):
            page_text = doc[idx].get_text("text") or ""
            if page_text.strip():
                chunks.append(page_text.strip())
        return PdfExtraction(
            page_count=page_count,
            embedded_title=str(meta.get("title") or "").strip(),
            embedded_author=str(meta.get("author") or "").strip(),
            text="\n\n".join(chunks),
            backend="pymupdf",
        )


def _extract_with_pypdf(pdf_path: Path, max_pages: int) -> PdfExtraction:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    page_count = len(reader.pages)
    meta: dict[str, object] = dict(reader.metadata) if reader.metadata else {}
    chunks: list[str] = []
    for idx in range(min(page_count, max_pages)):
        page_text = reader.pages[idx].extract_text() or ""
        if page_text.strip():
            chunks.append(page_text.strip())
    return PdfExtraction(
        page_count=page_count,
        embedded_title=str(meta.get("/Title") or "").strip(),
        embedded_author=str(meta.get("/Author") or "").strip(),
        text="\n\n".join(chunks),
        backend="pypdf",
    )


def _run_ocr_hook(pdf_path: Path, ocr_cmd_template: str, timeout: int = 60) -> str:
    """Invoke an optional external OCR command without shell=True."""
    tokens = shlex.split(ocr_cmd_template, posix=(os.name != "nt"))
    cmd = [token.replace("{pdf}", str(pdf_path)) for token in tokens]
    if not cmd:
        return ""
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode == 0:
        return (proc.stdout or "").strip()
    return ""


def extract_pdf(
    pdf_path: Path,
    *,
    max_pages: int = 3,
    max_chars: int = 8000,
    ocr_cmd: str | None = None,
    scanned_text_threshold: int = 40,
) -> PdfExtraction:
    """Extract leading text & metadata using PyMuPDF (if available) or pypdf."""
    result: PdfExtraction | None = None
    last_error: str | None = None

    for extractor in (_extract_with_pymupdf, _extract_with_pypdf):
        try:
            result = extractor(pdf_path, max_pages)
            break
        except ImportError:
            continue
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            continue

    if result is None:
        return PdfExtraction(error=last_error or "Unable to parse PDF")

    normalized_text = re.sub(r"\s+", " ", result.text).strip()
    if len(normalized_text) < scanned_text_threshold:
        result.is_likely_scanned = True
        effective_ocr = ocr_cmd if ocr_cmd is not None else os.environ.get("ZOTBATCH_OCR_CMD", "").strip()
        if effective_ocr:
            try:
                ocr_text = _run_ocr_hook(pdf_path, effective_ocr)
                if ocr_text:
                    result.text = ocr_text
                    result.ocr_applied = True
                    result.is_likely_scanned = len(re.sub(r"\s+", " ", ocr_text).strip()) < scanned_text_threshold
            except Exception as exc:  # noqa: BLE001
                result.error = f"OCR hook failed: {exc}"

    if len(result.text) > max_chars:
        result.text = result.text[:max_chars]

    return result
