"""Tests for G4 (stable primary key, lossless notes, scoped broken-link audit)
and G5 (Chinese FTS5 trigram hard-fail, <3-char LIKE fallback, isolated state_dir).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zotbatch.kb import (
    KBIndexError,
    KBStateDirError,
    kb_overview,
    kb_read,
    kb_search,
    sync_kb_vault,
    validate_vault,
)
from zotbatch.zotero_local import (
    ZoteroAnnotation,
    ZoteroAttachment,
    ZoteroCollection,
    ZoteroLibraryItem,
    ZoteroLibrarySnapshot,
)


def _build_snapshot(*, author_last: str = "Zhang", year: str = "2024", extra_ann: bool = False) -> ZoteroLibrarySnapshot:
    anns = [
        ZoteroAnnotation(
            key="ANN1",
            parent_attachment_key="ATT1",
            text="电催化反应过电位显著降低",
            comment="重要实验现象",
            page_label="3",
        )
    ]
    if extra_ann:
        anns.append(
            ZoteroAnnotation(
                key="ANN2",
                parent_attachment_key="ATT1",
                text="New pulsed potential mechanism discovered",
                comment="二轮新增批注",
                page_label="7",
            )
        )
    return ZoteroLibrarySnapshot(
        reachable=True,
        collections=[ZoteroCollection(key="C1", name="Catalysis", full_path=["Energy", "Catalysis"])],
        items=[
            ZoteroLibraryItem(
                key="AB12CD34",
                item_type="journalArticle",
                title="基于深度强化学习的电催化控制研究",
                creators=[{"creatorType": "author", "firstName": "Wei", "lastName": author_last}],
                year=year,
                publication="Journal of Catalysis",
                doi="10.1016/test-cat-01",
                abstract="本研究将深度强化学习应用于电催化系统。",
                tags=["topic:electrochem", "rl"],
                collection_keys=["C1"],
                collection_paths=[["Energy", "Catalysis"]],
                attachments=[
                    ZoteroAttachment(
                        key="ATT1",
                        parent_item_key="AB12CD34",
                        filename="paper.pdf",
                        content_type="application/pdf",
                    )
                ],
                annotations=anns,
            ),
            ZoteroLibraryItem(
                key="",  # Defensive missing-key fallback case ONLY
                item_type="report",
                title="Offline No-Key Technical Report",
                year="2025",
                tags=["zotbatch:needs-pdf"],
            ),
        ],
    )


def test_g4_stable_primary_key_aliases_lossless_notes_and_scoped_links(tmp_path: Path) -> None:
    vault = tmp_path / "obsidian-vault"
    state = tmp_path / "zotbatch-kb-state"

    snap1 = _build_snapshot(author_last="Zhang", year="2024", extra_ann=False)
    res1 = sync_kb_vault(snap1, vault, state_dir=state)
    assert res1["validation"]["ok"] is True

    card_path = vault / "papers" / "AB12CD34.md"
    assert card_path.is_file()
    # Defensive sha_<12> fallback created ONLY for item missing key
    sha_cards = list((vault / "papers").glob("sha_*.md"))
    assert len(sha_cards) == 1

    aliases_1 = json.loads((state / "aliases.json").read_text(encoding="utf-8"))
    old_citekey = aliases_1["AB12CD34"][0]

    # Simulate user adding custom YAML key + reading notes + uncreated Obsidian future link
    original = card_path.read_text(encoding="utf-8")
    custom_note = (
        "\n## My Deep Reading Notes\n"
        "这篇文章和 [[待写-机理分析]] 强相关，核心启发是脉冲电位调制。\n"
    )
    mutated = original.replace("---\n\n<!--", "reading_status: in-progress\nmy_rating: 5\n---\n\n<!--", 1) + custom_note
    card_path.write_text(mutated, encoding="utf-8")

    # Now Zotero updates author, year, and adds a new PDF annotation -> re-sync
    snap2 = _build_snapshot(author_last="Wang", year="2025", extra_ann=True)
    res2 = sync_kb_vault(snap2, vault, state_dir=state)
    assert res2["validation"]["ok"] is True
    # User's uncreated future link [[待写-机理分析]] MUST be a hint, NEVER an error!
    assert res2["validation"]["error_count"] == 0
    assert any(h["target"] == "待写-机理分析" for h in res2["validation"]["hints"])

    # File path unchanged; old citekey preserved in aliases; custom YAML & reading notes preserved byte-for-byte
    assert card_path.is_file()
    updated_text = card_path.read_text(encoding="utf-8")
    assert "reading_status: in-progress" in updated_text
    assert "my_rating: 5" in updated_text
    assert custom_note.strip() in updated_text
    assert "二轮新增批注" in updated_text
    assert old_citekey in updated_text

    # Historical citekey alias still resolves in L3 kb_read
    read_by_old_alias = kb_read(vault, old_citekey, state_dir=state, section="notes")
    assert read_by_old_alias["item_id"] == "AB12CD34"
    assert "待写-机理分析" in read_by_old_alias["content"]

    # G4 Counterexample 1: Broken link injected into MOC file -> MUST FAIL validation
    moc_path = vault / "_index" / "MOC-Collections.md"
    moc_path.write_text(moc_path.read_text(encoding="utf-8") + "\n- [[papers/NONEXISTENT99]]\n", encoding="utf-8")
    val_moc = validate_vault(vault, state_dir=state)
    assert val_moc["ok"] is False
    assert any(e["type"] == "broken_moc_link" for e in val_moc["errors"])

    # Restore MOC, then G4 Counterexample 2: Broken link inside managed block -> MUST FAIL validation
    sync_kb_vault(snap2, vault, state_dir=state)
    broken_managed = card_path.read_text(encoding="utf-8").replace(
        "<!-- zotbatch:managed:end -->",
        "- Broken Ref: [[topics/does-not-exist]]\n<!-- zotbatch:managed:end -->",
    )
    card_path.write_text(broken_managed, encoding="utf-8")
    val_managed = validate_vault(vault, state_dir=state)
    assert val_managed["ok"] is False
    assert any(e["type"] == "broken_managed_link" for e in val_managed["errors"])


def test_g5_chinese_fts5_trigram_short_like_and_counterexamples(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    state = tmp_path / "vault-state"
    snap = _build_snapshot()
    sync_kb_vault(snap, vault, state_dir=state)

    # Zero sqlite files inside vault
    assert list(vault.rglob("*.sqlite")) == []
    assert (state / "kb.sqlite").is_file()

    # L1 overview
    ov = kb_overview(vault, state_dir=state)
    assert ov["total_papers"] == 2
    assert ov["needs_pdf_count"] == 1

    # L2 search: 4-char & 3-char CJK via FTS5 trigram
    hit4 = kb_search(vault, "强化学习", state_dir=state)
    assert hit4["match_mode"] == "fts5_trigram"
    assert hit4["count"] == 1

    hit3 = kb_search(vault, "电催化", state_dir=state)
    assert hit3["match_mode"] == "fts5_trigram"
    assert hit3["count"] == 1

    # L2 search: 2-char CJK via automatic parameterized LIKE fallback
    hit2 = kb_search(vault, "强化", state_dir=state)
    assert hit2["match_mode"] == "like_short_query"
    assert hit2["count"] == 1

    # L2 search: English via FTS5 trigram
    hit_en = kb_search(vault, "Technical", state_dir=state)
    assert hit_en["match_mode"] == "fts5_trigram"
    assert hit_en["count"] == 1

    # G5 Counterexample 1: state_dir inside vault MUST raise KBStateDirError
    with pytest.raises(KBStateDirError):
        sync_kb_vault(snap, vault, state_dir=vault / "_index")

    # G5 Counterexample 2: stray sqlite file inside vault MUST FAIL validate_vault
    (vault / "stray.sqlite").write_bytes(b"")
    val_sql = validate_vault(vault, state_dir=state)
    assert val_sql["ok"] is False
    assert any(e["type"] == "sqlite_inside_vault" for e in val_sql["errors"])
    (vault / "stray.sqlite").unlink()

    # G5 Counterexample 3: unsupported tokenizer injected via tokenizer_factory MUST hard-fail
    with pytest.raises(KBIndexError, match="SQLite >= 3.34"):
        sync_kb_vault(
            snap,
            tmp_path / "vault2",
            state_dir=tmp_path / "vault2-state",
            tokenizer_factory=lambda: "nonexistent_trigram_sim",
        )
