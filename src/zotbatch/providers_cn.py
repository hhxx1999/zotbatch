"""Offline parsers for user-exported CNKI and Wanfang bibliography files."""

from __future__ import annotations

import re

from zotbatch.discovery import NEEDS_PDF_TAG, CandidatePaper
from zotbatch.identifiers import normalize_doi
from zotbatch.models import MetadataRecord
from zotbatch.providers import parse_author_name

_RIS_FIELD = re.compile(r"^([A-Z][A-Z0-9])\s+-\s*(.*)$")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_DOI = re.compile(r"10\.\d{4,9}/[^\s,，;；]+", re.IGNORECASE)
_REFERENCE = re.compile(
    r"^\s*\[\d+\]\s*(?P<authors>.+?)[.．。]\s*"
    r"(?P<title>.+?)\s*\[J\]\s*[.．。]\s*"
    r"(?P<journal>[^,，]+)\s*[,，]\s*"
    r"(?P<year>(?:19|20)\d{2})\s*[,，]\s*(?P<details>.*)$",
    re.IGNORECASE,
)
_DETAILS = re.compile(
    r"^\s*(?P<volume>\d+)\s*(?:\((?P<issue>[^)]+)\))?\s*"
    r":\s*(?P<pages>[A-Za-z]?\d+(?:\s*[-–—]\s*[A-Za-z]?\d+)?)"
)


def _extract_doi(text: str) -> str:
    match = _DOI.search(text)
    return normalize_doi(match.group().rstrip(".。．,，;；")) if match else ""


def _candidate(metadata: MetadataRecord) -> CandidatePaper:
    metadata.tags.append(NEEDS_PDF_TAG)
    return CandidatePaper(metadata=metadata, oa_status="closed_or_unknown")


def parse_ris(text: str, *, source: str = "cnki") -> list[CandidatePaper]:
    """Parse RIS records from a local export; repeated AU lines remain separate authors."""
    if source not in {"cnki", "wanfang"}:
        raise ValueError(f"Unsupported source: {source}")

    candidates: list[CandidatePaper] = []
    fields: dict[str, list[str]] = {}

    def finish() -> None:
        if not fields:
            return
        title = next(iter(fields.get("TI", [])), "").strip()
        if not title:
            return
        year_text = next(iter(fields.get("PY", [])), "")
        year_match = _YEAR.search(year_text)
        authors = [parse_author_name(name) for name in fields.get("AU", []) if name.strip()]
        start_page = next(iter(fields.get("SP", [])), "").strip()
        end_page = next(iter(fields.get("EP", [])), "").strip()
        pages = f"{start_page}-{end_page}" if start_page and end_page else start_page
        metadata = MetadataRecord(
            title=title,
            authors=authors,
            year=year_match.group() if year_match else "",
            publication=next(iter(fields.get("JO", [])), "").strip(),
            volume=next(iter(fields.get("VL", [])), "").strip(),
            issue=next(iter(fields.get("IS", [])), "").strip(),
            pages=pages,
            doi=_extract_doi(next(iter(fields.get("DO", [])), "")),
            abstract=next(iter(fields.get("AB", [])), "").strip(),
            source=source,
        )
        candidates.append(_candidate(metadata))

    for line in text.splitlines():
        match = _RIS_FIELD.match(line.strip())
        if not match:
            continue
        tag, value = match.groups()
        if tag == "TY":
            finish()
            fields = {"TY": [value]}
        elif tag == "ER":
            finish()
            fields = {}
        elif fields:
            fields.setdefault(tag, []).append(value)
    finish()
    return candidates


def _parse_reference_text(text: str, source: str) -> list[CandidatePaper]:
    candidates: list[CandidatePaper] = []
    blocks: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^\[\d+\]", stripped):
            blocks.append(stripped)
        elif blocks and stripped:
            blocks[-1] += " " + stripped

    for block in blocks:
        match = _REFERENCE.match(block)
        if not match:
            continue
        details = _DETAILS.match(match["details"])
        author_names = re.split(r"\s*[,，;；]\s*", match["authors"])
        metadata = MetadataRecord(
            title=match["title"].strip(),
            authors=[parse_author_name(name) for name in author_names if name.strip()],
            year=match["year"],
            publication=match["journal"].strip(),
            volume=details["volume"] if details else "",
            issue=(details["issue"] or "") if details else "",
            pages=re.sub(r"\s+", "", details["pages"]) if details else "",
            doi=_extract_doi(block),
            source=source,
        )
        candidates.append(_candidate(metadata))
    return candidates


def parse_cnki_text(text: str) -> list[CandidatePaper]:
    """Parse local CNKI journal references in numbered [J] citation style."""
    return _parse_reference_text(text, "cnki")


def parse_wanfang_text(text: str) -> list[CandidatePaper]:
    """Parse Wanfang text using the same numbered journal reference style."""
    return _parse_reference_text(text, "wanfang")