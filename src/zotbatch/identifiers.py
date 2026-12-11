"""Canonical forms for identifiers shared by discovery and Zotero indexing."""

from __future__ import annotations

import re


def normalize_doi(value: str) -> str:
    cleaned = value.strip().lower()
    cleaned = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", cleaned)
    cleaned = re.sub(r"^doi:\s*", "", cleaned)
    return cleaned.rstrip(".,;)")


def normalize_arxiv_id(value: str) -> str:
    cleaned = re.sub(r"^arxiv:", "", value.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"^https?://arxiv\.org/(?:abs|pdf)/", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\.pdf$", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"v\d+$", "", cleaned.lower())
