"""Tests for PDF extraction, identifier regexes, and recursive directory scanner."""

from __future__ import annotations

from pathlib import Path

from zotbatch.pdf_extract import extract_identifiers
from zotbatch.scanner import scan_directory


def test_extract_identifiers_parses_doi_arxiv_pmid_isbn_cnki() -> None:
    text = (
        "中国知网 硕士学位论文\n"
        "DOI: 10.1038/s41586-021-03819-2.\n"
        "Also posted at arXiv:2305.12345v2 and PMID: 34265844.\n"
        "ISBN 978-0-262-03384-8\n"
    )
    ids = extract_identifiers(text)
    assert ids.doi == "10.1038/s41586-021-03819-2"
    assert ids.arxiv_id == "2305.12345v2"
    assert ids.pmid == "34265844"
    assert ids.isbn == "9780262033848"
    assert ids.cnki_hint is True


def test_scan_directory_maps_collections_hashes_and_scanned_flag(sample_pdf_corpus: Path) -> None:
    records = scan_directory(sample_pdf_corpus, root_collection="Library/2026")
    assert len(records) == 4

    by_name = {r.file_name: r for r in records}

    att = by_name["Attention_2017.pdf"]
    assert att.collection_path == ["Library", "2026", "AI", "Transformers"]
    assert att.identifiers.doi == "10.48550/arXiv.1706.03762"
    assert att.identifiers.arxiv_id == "1706.03762"
    assert att.is_likely_scanned is False

    dup = by_name["copy_of_attention.pdf"]
    assert dup.sha256 == att.sha256

    zh = by_name["2024_深度强化学习控制研究.pdf"]
    assert zh.embedded_title == "基于深度强化学习的非线性系统控制研究"
    assert zh.collection_path == ["Library", "2026", "Chinese"]

    scanned = by_name["scan_001.pdf"]
    assert scanned.is_likely_scanned is True
    assert scanned.collection_path == ["Library", "2026", "Scanned"]
