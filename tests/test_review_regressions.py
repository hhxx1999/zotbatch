from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import pytest

from zotbatch import __version__
from zotbatch.discovery import (
    CandidatePaper,
    PdfHookSecurityError,
    _search_arxiv,
    build_fetch_plan,
    deduplicate_candidates,
    validate_and_run_pdf_hook,
)
from zotbatch.kb import _split_frontmatter, kb_read, kb_search, sync_kb_vault
from zotbatch.mcp_server import TOOL_DEFINITIONS
from zotbatch.models import MetadataRecord
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.zotero_local import (
    ExistingLibraryIndex,
    ZoteroLibraryItem,
    ZoteroLibrarySnapshot,
    ZoteroLocalClient,
)


def _snapshot(items: list[ZoteroLibraryItem], collections=None) -> ZoteroLibrarySnapshot:
    return ZoteroLibrarySnapshot(reachable=True, items=items, collections=collections or [])


def _item(key="A1", title="Electrochemistry paper", **kwargs):
    return ZoteroLibraryItem(key=key, item_type="journalArticle", title=title, **kwargs)


def test_a1_kb_read_rejects_vault_escape_and_hostile_alias(tmp_path):
    vault, state = tmp_path / "vault", tmp_path / "state"
    (vault / "papers").mkdir(parents=True)
    secret = vault / "outside_secret.md"
    secret.write_text("TOP_SECRET_OUTSIDE_VAULT", encoding="utf-8")
    with pytest.raises(ValueError):
        kb_read(vault, "../outside_secret", state_dir=state)
    (state).mkdir()
    (state / "aliases.json").write_text(json.dumps({"../outside_secret": ["leak"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        kb_read(vault, "leak", state_dir=state)


def test_a2_pdf_hook_checks_executable_after_substitution_and_never_spawns(tmp_path):
    with patch("zotbatch.discovery.subprocess.run") as run:
        with pytest.raises(PdfHookSecurityError):
            validate_and_run_pdf_hook(
                hook_cmd_template="{doi}/evil_not_allowlisted {output}", allow_pdf_hook=True,
                allowlist={"evil_not_allowlisted"}, doi="10.1000/demo", title="T",
                output_pdf_path=tmp_path / "out.pdf",
            )
        run.assert_not_called()


def test_a3_fetch_plan_normalizes_existing_doi_and_arxiv_versions(tmp_path):
    candidates = [
        CandidatePaper(MetadataRecord(title="doi", doi="10.1038/demo.1", source="test")),
        CandidatePaper(MetadataRecord(title="arxiv", arxiv_id="2401.12345v2", source="test")),
    ]
    lib = ExistingLibraryIndex(reachable=True, dois={"https://doi.org/10.1038/demo.1": "Z1"}, arxiv_ids={"2401.12345v1": "Z2"})
    plan, _ = build_fetch_plan(candidates, download_dir=tmp_path, library_index=lib)
    assert all(x.action != "create" for x in plan.items)


def test_a4_dedup_merges_transitive_doi_arxiv_chain():
    papers = [
        CandidatePaper(MetadataRecord(title="A", doi="10.1000/x", source="x")),
        CandidatePaper(MetadataRecord(title="B", doi="10.1000/x", arxiv_id="2401.00001", source="x")),
        CandidatePaper(MetadataRecord(title="C", arxiv_id="2401.00001v2", source="x")),
    ]
    merged = deduplicate_candidates(papers)
    assert len(merged) == 1
    assert merged[0].metadata.doi == "10.1000/x"
    assert merged[0].metadata.arxiv_id.startswith("2401.00001")


def test_a5_kb_sync_preserves_user_alias_in_frontmatter(tmp_path):
    vault, state = tmp_path / "vault", tmp_path / "state"
    sync_kb_vault(_snapshot([_item()]), vault, state_dir=state)
    card = vault / "papers" / "A1.md"
    text = card.read_text(encoding="utf-8").replace("aliases:\n", 'aliases:\n  - "my-custom-alias"\n', 1)
    card.write_text(text, encoding="utf-8")
    sync_kb_vault(_snapshot([_item()]), vault, state_dir=state)
    assert '"my-custom-alias"' in card.read_text(encoding="utf-8").split("\n---\n", 1)[0]


def test_a6_frontmatter_closing_delimiter_at_eof_parses_as_yaml():
    entries, body = _split_frontmatter("---\ncustom_key: keep_me\n---")
    assert dict(entries)["custom_key"] == "custom_key: keep_me"
    assert body == ""


def test_a7_short_like_query_wildcards_are_literal(tmp_path):
    vault, state = tmp_path / "vault", tmp_path / "state"
    sync_kb_vault(_snapshot([_item(title="ordinary paper")]), vault, state_dir=state)
    conn = sqlite3.connect(state / "kb.sqlite")
    conn.execute("UPDATE docs_meta SET citekey='plain', aliases_text='plain', title='plain', tags_text='plain', abstract='plain', annotations_text='plain', user_notes='plain'")
    conn.commit()
    conn.close()
    assert kb_search(vault, "%", state_dir=state)["count"] == 0
    assert kb_search(vault, "_", state_dir=state)["count"] == 0


def test_a8_provider_user_agent_uses_package_version():
    resolver = MetadataResolver(ResolverConfig())
    assert resolver._headers()["User-Agent"].startswith(f"zotbatch/{__version__} ")


def test_b2_stable_id_collision_fails_before_any_card_is_written(tmp_path):
    items = [_item("A/B", "one"), _item("A?B", "two")]
    with pytest.raises(ValueError, match="collision"):
        sync_kb_vault(_snapshot(items), tmp_path / "vault", state_dir=tmp_path / "state")
    assert list((tmp_path / "vault" / "papers").glob("*.md")) == []


def test_b3_removed_collection_topic_file_is_cleaned(tmp_path):
    item = _item(collection_paths=[["Old Topic"]])
    vault, state = tmp_path / "vault", tmp_path / "state"
    sync_kb_vault(_snapshot([item]), vault, state_dir=state)
    old = vault / "topics" / "old-topic.md"
    assert old.exists()
    sync_kb_vault(_snapshot([_item()]), vault, state_dir=state)
    assert not old.exists()


def test_b4_arxiv_search_applies_year_from_to_query():
    urls = []
    def fake_get(url, headers, timeout):
        urls.append(url)
        return 200, b'<feed xmlns="http://www.w3.org/2005/Atom" />'
    _search_arxiv("catalyst", limit=5, timeout=1, http_get=fake_get, year_from=2022)
    assert "submittedDate:[202201010000 TO 999912312359]" in urllib.parse.unquote(urls[0])


def test_b5_mcp_library_query_schema_declares_execution_options():
    schema = next(x["inputSchema"] for x in TOOL_DEFINITIONS if x["name"] == "zotbatch_library_query")
    assert {"timeout", "include_annotations"} <= set(schema["properties"])


def test_b7_dry_run_does_not_tag_existing_open_access_identifiers_as_needs_pdf(tmp_path):
    c = CandidatePaper(MetadataRecord(title="preprint", arxiv_id="2401.12345", source="arxiv"),
                       oa_status="open_access", pmc_id="PMC123")
    plan, _ = build_fetch_plan([c], download_dir=tmp_path, library_index=ExistingLibraryIndex(reachable=True), download_pdfs=False)
    assert "zotbatch:needs-pdf" not in plan.items[0].metadata.tags


def test_b1_annotation_page_truncation_propagates_to_snapshot(monkeypatch):
    def fake_get(url, _headers, _timeout):
        if "/collections" in url:
            return 200, b"[]"
        return 200, b"[]"

    client = ZoteroLocalClient(http_get=fake_get, sleep_fn=lambda _: None)
    original = client._paginate_endpoint
    top = [{"key": "P1", "data": {"key": "P1", "itemType": "journalArticle", "title": "Paper"}}]
    attachment = [{"key": "ATT1", "data": {"key": "ATT1", "itemType": "attachment", "parentItem": "P1", "contentType": "application/pdf", "filename": "paper.pdf"}}]
    annotation = [{"key": "AN1", "data": {"key": "AN1", "itemType": "annotation", "parentItem": "ATT1", "annotationText": "mark"}}]

    def paginate(endpoint, **kwargs):
        if endpoint.endswith("/children"):
            return annotation, 1, True
        if endpoint.endswith("/collections"):
            return [], 1, False
        if endpoint.endswith("/items/top"):
            return top, 1, False
        if endpoint == "/api/users/0/items":
            return attachment, 1, False
        return original(endpoint, **kwargs)

    monkeypatch.setattr(client, "_paginate_endpoint", paginate)
    snap = client.fetch_library_snapshot(include_annotations=True)
    assert snap.truncated is True


def test_b6_possible_duplicate_refs_are_stable_after_sort_and_truncate(monkeypatch):
    import zotbatch.discovery as discovery

    a = CandidatePaper(MetadataRecord(title="Electrochemical reduction of carbon dioxide", source="openalex"), cited_by_count=20)
    b = CandidatePaper(MetadataRecord(title="Electrochemical reduction of carbon dioxide", source="crossref"), cited_by_count=2)
    monkeypatch.setattr(discovery, "_search_openalex", lambda *args, **kwargs: [a, b])
    monkeypatch.setattr(discovery, "_search_crossref", lambda *args, **kwargs: [])
    monkeypatch.setattr(discovery, "_search_arxiv", lambda *args, **kwargs: [])
    result = discovery.search_literature("carbon dioxide", limit=1, sources=("openalex", "crossref", "arxiv"))
    assert all(not ref.startswith("idx:") for paper in result for ref in paper.possible_duplicate_of)


def test_b8_m1_contract_and_write_endpoints_remain_frozen():
    contract = json.loads(Path("docs/contracts/m1-verification-contract.json").read_text(encoding="utf-8"))
    baseline = contract["baseline_commit"]
    present = subprocess.run(["git", "cat-file", "-e", f"{baseline}^{{commit}}"], check=False)
    if present.returncode != 0:
        pytest.skip(f"frozen M1 baseline {baseline} is not present in this checkout")
    contract_path = Path("docs/contracts/m1-verification-contract.json")
    assert hashlib.sha256(contract_path.read_bytes()).hexdigest().startswith("bd9604fdb84e3e2a")
    baseline_bridge = subprocess.run(
        ["git", "show", f"{baseline}:zotero-bridge/bridge-server.js"],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert baseline_bridge.returncode == 0
    current_bridge = Path("zotero-bridge/bridge-server.js").read_text(encoding="utf-8")
    endpoint_pattern = re.compile(r'if \(method === "(GET|POST)" && path === "([^"]+)"\)')
    current_endpoints = endpoint_pattern.findall(current_bridge)
    baseline_endpoints = endpoint_pattern.findall(baseline_bridge.stdout)
    # 2026-12-14: M1 endpoints stay frozen; M2 adds exactly the three write endpoints.
    assert all(ep in current_endpoints for ep in baseline_endpoints)
    added_endpoints = [ep for ep in current_endpoints if ep not in baseline_endpoints]
    assert added_endpoints == [
        ("POST", "/v1/items/create"),
        ("POST", "/v1/organize/apply"),
        ("POST", "/v1/organize/undo"),
    ]
