"""Tests for multi-source metadata waterfall, Chinese heuristics, and LLM fallback."""

from __future__ import annotations

import json

from zotbatch.models import IdentifierHints, ScanRecord
from zotbatch.providers import MetadataResolver, ResolverConfig, extract_heuristic_metadata


def _make_scan(**kwargs) -> ScanRecord:
    defaults = dict(
        file_path="/tmp/paper.pdf",
        relative_path="paper.pdf",
        file_name="paper.pdf",
        size_bytes=1234,
        sha256="a" * 64,
        extracted_text="",
        identifiers=IdentifierHints(),
    )
    defaults.update(kwargs)
    return ScanRecord(**defaults)


def test_crossref_doi_resolution() -> None:
    def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes]:
        assert "api.crossref.org/works/" in url
        payload = {
            "message": {
                "title": ["Highly Accurate Protein Structure Prediction with AlphaFold"],
                "author": [{"given": "John", "family": "Jumper"}],
                "published-print": {"date-parts": [[2021, 8, 26]]},
                "container-title": ["Nature"],
                "volume": "596",
                "issue": "7873",
                "page": "583-589",
                "DOI": "10.1038/s41586-021-03819-2",
                "type": "journal-article",
            }
        }
        return 200, json.dumps(payload).encode("utf-8")

    resolver = MetadataResolver(ResolverConfig(offline=False), http_get=fake_get)
    scan = _make_scan(identifiers=IdentifierHints(doi="10.1038/s41586-021-03819-2"))
    entry = resolver.resolve_one(scan)

    assert entry.metadata.source == "crossref"
    assert entry.metadata.confidence >= 0.95
    assert entry.metadata.year == "2021"
    assert entry.metadata.publication == "Nature"
    assert entry.metadata.authors[0].last_name == "Jumper"


def test_arxiv_resolution() -> None:
    atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Attention Is All You Need</title>
        <published>2017-06-12T17:57:34Z</published>
        <summary>The dominant sequence transduction models...</summary>
        <author><name>Ashish Vaswani</name></author>
      </entry>
    </feed>"""

    def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes]:
        assert "export.arxiv.org" in url
        return 200, atom_xml

    resolver = MetadataResolver(ResolverConfig(offline=False), http_get=fake_get)
    scan = _make_scan(identifiers=IdentifierHints(arxiv_id="1706.03762"))
    entry = resolver.resolve_one(scan)

    assert entry.metadata.source == "arxiv"
    assert entry.metadata.item_type == "preprint"
    assert entry.metadata.year == "2017"
    assert entry.metadata.arxiv_id == "1706.03762"


def test_chinese_thesis_heuristic_offline() -> None:
    scan = _make_scan(
        file_name="2024_智能电网调度研究.pdf",
        embedded_title="面向新型电力系统的智能调度优化研究",
        embedded_author="李明",
        extracted_text="清华大学 博士学位论文 2024年\n面向新型电力系统的智能调度优化研究\n作者：李明",
    )
    meta = extract_heuristic_metadata(scan)
    assert meta.item_type == "thesis"
    assert meta.publication == "清华大学"
    assert meta.language == "zh-CN"
    assert meta.year == "2024"
    assert meta.authors[0].full_name == "李明"
    assert meta.to_zotero_item()["creators"][0] == {"creatorType": "author", "name": "李明"}


def test_llm_fallback_triggers_on_low_confidence() -> None:
    def fake_post(url: str, payload: dict, headers: dict, _timeout: float) -> tuple[int, bytes]:
        assert url.endswith("/chat/completions")
        assert headers["Authorization"] == "Bearer test-key"
        resp = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "title": "2025年中国大模型产业发展白皮书",
                                "item_type": "report",
                                "authors": ["中国信息通信研究院"],
                                "year": "2025",
                                "publication": "中国信息通信研究院",
                                "doi": "",
                                "language": "zh-CN",
                                "confidence": 0.82,
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    cfg = ResolverConfig(
        offline=True,
        enable_llm_fallback=True,
        llm_base_url="https://mock-llm.local/v1",
        llm_api_key="test-key",
        llm_model="gpt-4o-mini",
    )
    resolver = MetadataResolver(cfg, http_post_json=fake_post)
    scan = _make_scan(file_name="report_scan.pdf", is_likely_scanned=True, extracted_text="白皮书 2025")
    entry = resolver.resolve_one(scan)

    assert entry.metadata.source == "llm:gpt-4o-mini"
    assert entry.metadata.item_type == "report"
    assert entry.metadata.confidence == 0.82
    assert entry.metadata.year == "2025"
