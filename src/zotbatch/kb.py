"""Obsidian-compatible Markdown Knowledge Base projection and SQLite FTS5 trigram index.

Contract invariants (M1 / 0.1.5):
- Field-level SoT:
  * Zotero owns bibliographic metadata, collections, tags, PDF attachments & annotations
    (written only inside `zot_*` YAML keys, `<!-- zotbatch:managed:start/end -->`,
    `<!-- zotbatch:annotations:start/end -->`, and MOC files).
  * Vault Markdown owns user/Agent reading notes (outside managed fences) and all custom
    non-`zot_*` YAML frontmatter keys — preserved byte-for-byte on every `kb sync`.
- Primary key stability:
  * Filename is locked to `papers/<ZOTERO_ITEM_KEY>.md` (defensive fallback to
    `papers/sha_<sha256[:12]>.md` ONLY when a Zotero record lacks `key`).
  * Human-readable citekeys are stored in YAML `aliases` and `<state_dir>/aliases.json`.
- Isolated state directory:
  * Default `state_dir` is `<vault>/../.zotbatch-kb` (configurable per vault).
  * Placing `state_dir` inside `vault_dir` raises `KBStateDirError` so `kb.sqlite` never
    pollutes Obsidian search/sync.
- FTS5 Chinese search:
  * Explicitly requires `tokenize='trigram'` (SQLite >= 3.34); hard-fails with
    `KBIndexError` if unavailable (never silently falls back to `unicode61`).
  * Automatically uses parameterized `LIKE` for queries < 3 characters (e.g., 2-char CJK).
- Scoped broken-link audit:
  * Broken `[[...]]` links in MOCs or managed blocks are reported as ERRORS.
  * Unresolved future links in user reading notes (e.g. `[[待写-机理分析]]`) are HINTs only.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from zotbatch.models import utc_now_iso
from zotbatch.zotero_local import ZoteroLibraryItem, ZoteroLibrarySnapshot

MANAGED_START = "<!-- zotbatch:managed:start -->"
MANAGED_END = "<!-- zotbatch:managed:end -->"
ANNOTATIONS_START = "<!-- zotbatch:annotations:start -->"
ANNOTATIONS_END = "<!-- zotbatch:annotations:end -->"

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

CONTROLLED_YAML_KEYS = {
    "id",
    "zot_key",
    "zot_citekey",
    "zot_item_type",
    "zot_year",
    "zot_doi",
    "zot_arxiv",
    "zot_publication",
    "zot_collections",
    "zot_tags",
    "zot_needs_pdf",
    "zot_synced_at",
    "aliases",
}


class KBStateDirError(ValueError):
    """Raised when kb state_dir is improperly placed inside the Obsidian vault directory."""


class KBIndexError(RuntimeError):
    """Raised when SQLite FTS5 trigram indexing cannot be initialized (hard-fail, no silent fallback)."""


def resolve_state_dir(vault_dir: Path, state_dir: Path | None = None) -> Path:
    """Resolve and validate that state_dir is strictly outside vault_dir."""
    v_abs = vault_dir.resolve()
    s_abs = (state_dir.resolve() if state_dir is not None else (v_abs.parent / ".zotbatch-kb").resolve())

    if s_abs == v_abs or v_abs in s_abs.parents:
        raise KBStateDirError(
            f"KB state_dir ({s_abs}) must live OUTSIDE the Obsidian vault ({v_abs}) "
            "to avoid polluting Obsidian search and sync with kb.sqlite."
        )
    return s_abs


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip().lower())
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned[:64] or "untitled"


def stable_item_id(item: ZoteroLibraryItem) -> str:
    """Return immutable file stem: Zotero item key, or defensive sha_<12> ONLY if key is missing."""
    key = (item.key or "").strip()
    if key:
        return re.sub(r"[^A-Za-z0-9_-]+", "_", key)
    # Defensive fallback ONLY when Zotero record lacks 'key'
    fingerprint = f"{item.doi}|{item.arxiv_id}|{item.title}|{item.year}"
    return f"sha_{hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:12]}"


def make_human_citekey(item: ZoteroLibraryItem) -> str:
    """Build a human-readable citekey (stored in YAML aliases, never as the filename)."""
    lead = "paper"
    if item.creators:
        c0 = item.creators[0]
        raw = str(c0.get("lastName") or c0.get("name") or "").strip()
        ascii_part = re.sub(r"[^A-Za-z0-9]+", "", raw).lower()
        if ascii_part:
            lead = ascii_part[:16]
        else:
            cjk_part = "".join(CJK_RE.findall(raw))[:6]
            if cjk_part:
                lead = cjk_part

    year = item.year or "nd"
    words = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]{2,4}", item.title or "")
    stop = {"a", "an", "the", "of", "on", "in", "for", "with", "to", "and", "based", "基于"}
    title_tok = next((w.lower() for w in words if w.lower() not in stop and len(w) >= 2), "doc")
    return f"{lead}{year}_{title_tok[:16]}"


def _yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _split_frontmatter(text: str) -> tuple[list[tuple[str, str]], str]:
    """Parse top-level YAML frontmatter preserving raw custom lines byte-for-byte."""
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return [], text
    normalized = text.replace("\r\n", "\n")
    fm_content = normalized[4:]
    closing = re.search(r"(?m)^---[ \t]*$", fm_content)
    if closing is None:
        return [], text
    fm_raw = fm_content[: closing.start()].removesuffix("\n")
    body_start = 4 + closing.end()
    body = normalized[body_start:]
    if body.startswith("\n"):
        body = body[1:]

    entries: list[tuple[str, str]] = []
    current_key: str | None = None
    current_lines: list[str] = []

    for line in fm_raw.split("\n"):
        if line and not line[0].isspace() and ":" in line:
            if current_key is not None:
                entries.append((current_key, "\n".join(current_lines)))
            current_key = line.split(":", 1)[0].strip()
            current_lines = [line]
        elif current_key is not None:
            current_lines.append(line)

    if current_key is not None:
        entries.append((current_key, "\n".join(current_lines)))

    return entries, body


def _extract_user_notes(existing_body: str) -> str:
    """Remove managed & annotations blocks to preserve user/Agent reading notes byte-for-byte."""
    body = existing_body.replace("\r\n", "\n")

    def _strip_block(src: str, start_marker: str, end_marker: str) -> str:
        s = src.find(start_marker)
        e = src.find(end_marker)
        if s != -1 and e != -1 and e >= s:
            before = src[:s]
            after = src[e + len(end_marker) :]
            return before + after
        return src

    stripped = _strip_block(body, MANAGED_START, MANAGED_END)
    stripped = _strip_block(stripped, ANNOTATIONS_START, ANNOTATIONS_END)
    # Remove leading blank lines introduced right between removed blocks
    return stripped.lstrip("\n")


def _render_yaml_list(key: str, values: list[str]) -> str:
    if not values:
        return f"{key}: []"
    lines = [f"{key}:"]
    for v in values:
        lines.append(f"  - {_yaml_quote(v)}")
    return "\n".join(lines)


def _render_card(
    item: ZoteroLibraryItem,
    *,
    item_id: str,
    citekey: str,
    all_aliases: list[str],
    topic_slugs: dict[str, str],
    synced_at: str,
    existing_text: str | None,
) -> tuple[str, str]:
    """Render a paper card preserving custom YAML keys and user reading notes byte-for-byte.

    Returns (full_markdown, preserved_user_notes).
    """
    custom_yaml_blocks: list[str] = []
    preserved_notes = ""

    if existing_text is not None:
        fm_entries, old_body = _split_frontmatter(existing_text)
        for k, raw_block in fm_entries:
            if k not in CONTROLLED_YAML_KEYS:
                custom_yaml_blocks.append(raw_block)
        preserved_notes = _extract_user_notes(old_body)

    if not preserved_notes.strip():
        preserved_notes = "## Reading Notes (User / Agent Owned)\n\n<!-- Write reading notes & links below; zotbatch kb sync will never overwrite this section. -->\n"

    col_paths_str = ["/".join(p) for p in item.collection_paths]
    needs_pdf = (not item.has_pdf) or ("zotbatch:needs-pdf" in item.tags)

    yaml_lines = [
        "---",
        f"id: {_yaml_quote(item_id)}",
        f"zot_key: {_yaml_quote(item.key)}",
        f"zot_citekey: {_yaml_quote(citekey)}",
        f"zot_item_type: {_yaml_quote(item.item_type)}",
        f"zot_year: {_yaml_quote(item.year)}",
        f"zot_doi: {_yaml_quote(item.doi)}",
        f"zot_arxiv: {_yaml_quote(item.arxiv_id)}",
        f"zot_publication: {_yaml_quote(item.publication)}",
        _render_yaml_list("zot_collections", col_paths_str),
        _render_yaml_list("zot_tags", item.tags),
        f"zot_needs_pdf: {'true' if needs_pdf else 'false'}",
        f"zot_synced_at: {_yaml_quote(synced_at)}",
        _render_yaml_list("aliases", all_aliases),
    ]
    yaml_lines.extend(custom_yaml_blocks)
    yaml_lines.append("---")

    creator_names = []
    for c in item.creators:
        full = str(c.get("name") or f"{c.get('firstName', '')} {c.get('lastName', '')}").strip()
        if full:
            creator_names.append(full)

    topic_links = [
        f"[[topics/{topic_slugs[cp]}|{cp}]]" for cp in col_paths_str if cp in topic_slugs
    ]

    managed_lines = [
        MANAGED_START,
        f"# {item.title or item_id}",
        "",
        f"- **Citekey**: `{citekey}` · **Zotero Key**: `{item.key or item_id}`",
        f"- **Authors**: {', '.join(creator_names) if creator_names else 'Unknown'}",
        f"- **Year / Venue**: {item.year or 'n.d.'} · {item.publication or '-'}",
        f"- **Identifiers**: DOI=`{item.doi or '-'}` · arXiv=`{item.arxiv_id or '-'}`",
        f"- **Collections**: {', '.join(topic_links) if topic_links else '(uncollected)'}",
        f"- **Tags**: {', '.join(f'`{t}`' for t in item.tags) if item.tags else '-'}",
    ]
    if item.url:
        managed_lines.append(f"- **URL**: {item.url}")
    if item.attachments:
        att_list = ", ".join(f"`{a.filename or a.title or a.key}`" for a in item.attachments)
        managed_lines.append(f"- **Attachments**: {att_list}")
    elif needs_pdf:
        managed_lines.append("- **Attachments**: *(missing PDF — see [[_index/MOC-Needs-PDF|Needs PDF]])*")

    if item.abstract:
        managed_lines.extend(["", "### Abstract", "", item.abstract])
    managed_lines.append(MANAGED_END)

    ann_lines = [ANNOTATIONS_START]
    if item.annotations:
        ann_lines.extend(["## Zotero PDF Annotations", ""])
        for ann in item.annotations:
            loc = f"p.{ann.page_label}" if ann.page_label else "PDF"
            if ann.text:
                ann_lines.append(f"> ({loc}) {ann.text}")
            if ann.comment:
                ann_lines.append(f"- **Comment**: {ann.comment}")
            ann_lines.append("")
    ann_lines.append(ANNOTATIONS_END)

    full_md = (
        "\n".join(yaml_lines)
        + "\n\n"
        + "\n".join(managed_lines)
        + "\n\n"
        + "\n".join(ann_lines)
        + "\n\n"
        + preserved_notes
    )
    if not full_md.endswith("\n"):
        full_md += "\n"
    return full_md, preserved_notes


def _load_aliases(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): [str(v) for v in vals] for k, vals in raw.items() if isinstance(vals, list)}
    except Exception:  # noqa: BLE001
        return {}


def _init_fts_database(
    db_path: Path,
    *,
    tokenizer: str = "trigram",
    tokenizer_factory: Callable[[], str] | None = None,
) -> sqlite3.Connection:
    """Create/reset the SQLite FTS5 trigram database. Hard-fails if trigram is unavailable."""
    eff_tok = tokenizer_factory() if tokenizer_factory is not None else tokenizer
    if not re.match(r"^[A-Za-z0-9_]+$", eff_tok):
        raise KBIndexError(f"Invalid FTS5 tokenizer name: '{eff_tok}'. SQLite >= 3.34 with 'trigram' is required.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE IF EXISTS docs_fts")
        conn.execute("DROP TABLE IF EXISTS docs_meta")
        conn.execute(
            """
            CREATE TABLE docs_meta (
                item_id TEXT PRIMARY KEY,
                zot_key TEXT NOT NULL,
                citekey TEXT NOT NULL,
                aliases_text TEXT NOT NULL,
                title TEXT NOT NULL,
                year TEXT NOT NULL,
                tags_text TEXT NOT NULL,
                collections_text TEXT NOT NULL,
                abstract TEXT NOT NULL,
                annotations_text TEXT NOT NULL,
                user_notes TEXT NOT NULL,
                card_rel_path TEXT NOT NULL
            )
            """
        )
        try:
            conn.execute(
                f"CREATE VIRTUAL TABLE docs_fts USING fts5("
                f"item_id UNINDEXED, title, aliases_text, tags_text, abstract, annotations_text, user_notes, "
                f"tokenize='{eff_tok}')"
            )
        except sqlite3.OperationalError as exc:
            conn.close()
            raise KBIndexError(
                f"Failed to initialize SQLite FTS5 with tokenizer '{eff_tok}' "
                f"(SQLite runtime version {sqlite3.sqlite_version}). "
                f"SQLite >= 3.34 with built-in FTS5 'trigram' tokenizer is required; "
                f"silent fallback to unicode61 is forbidden. Original error: {exc}"
            ) from exc
        conn.commit()
        return conn
    except Exception:
        conn.close()
        raise


def sync_kb_vault(
    snapshot: ZoteroLibrarySnapshot,
    vault_dir: Path,
    *,
    state_dir: Path | None = None,
    tokenizer: str = "trigram",
    tokenizer_factory: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Project a ZoteroLibrarySnapshot idempotently into an Obsidian-compatible Vault + FTS5 index."""
    v_dir = vault_dir.resolve()
    s_dir = resolve_state_dir(v_dir, state_dir)

    # Reject lossy filename collisions before creating directories, databases, or cards.
    ids_to_keys: dict[str, str] = {}
    for item in snapshot.items:
        iid = stable_item_id(item)
        original_key = (item.key or "").strip()
        previous_key = ids_to_keys.get(iid)
        if previous_key is not None and previous_key != original_key:
            raise ValueError(f"stable item id collision: {previous_key!r} and {original_key!r} both map to {iid!r}")
        if previous_key is not None:
            raise ValueError(f"duplicate stable item id collision: {original_key!r} maps to {iid!r} more than once")
        ids_to_keys[iid] = original_key

    papers_dir = v_dir / "papers"
    topics_dir = v_dir / "topics"
    index_dir = v_dir / "_index"
    for d in (papers_dir, topics_dir, index_dir, s_dir):
        d.mkdir(parents=True, exist_ok=True)

    aliases_path = s_dir / "aliases.json"
    alias_history = _load_aliases(aliases_path)
    previous_moc_path = index_dir / "MOC-Collections.md"
    previous_moc = previous_moc_path.read_text(encoding="utf-8") if previous_moc_path.is_file() else ""
    synced_at = utc_now_iso()

    # Build deterministic topic slugs for all collections
    topic_slugs: dict[str, str] = {}
    used_slugs: set[str] = set()
    all_col_paths = sorted(
        {"/".join(c.full_path) for c in snapshot.collections if c.full_path}
        | {"/".join(p) for it in snapshot.items for p in it.collection_paths if p}
    )
    for cp in all_col_paths:
        base_slug = _slugify(cp.replace("/", "-"))
        slug = base_slug
        n = 2
        while slug in used_slugs:
            slug = f"{base_slug}-{n}"
            n += 1
        used_slugs.add(slug)
        topic_slugs[cp] = slug

    db_path = s_dir / "kb.sqlite"
    conn = _init_fts_database(db_path, tokenizer=tokenizer, tokenizer_factory=tokenizer_factory)

    by_collection: dict[str, list[tuple[str, str, str]]] = {cp: [] for cp in all_col_paths}
    by_tag: dict[str, list[tuple[str, str, str]]] = {}
    needs_pdf_list: list[tuple[str, str, str]] = []

    cards_written = 0
    cards_updated_preserving_notes = 0

    try:
        for item in snapshot.items:
            iid = stable_item_id(item)
            citekey = make_human_citekey(item)

            card_path = papers_dir / f"{iid}.md"
            existing_text = card_path.read_text(encoding="utf-8") if card_path.is_file() else None
            if existing_text is not None:
                cards_updated_preserving_notes += 1

            prev_aliases = alias_history.get(iid, [])
            user_aliases: list[str] = []
            if existing_text is not None:
                existing_entries, _ = _split_frontmatter(existing_text)
                raw_aliases = next((value for key, value in existing_entries if key == "aliases"), "")
                for line in raw_aliases.splitlines()[1:]:
                    match = re.match(r"\s*-\s*(.*?)\s*$", line)
                    if match:
                        value = match.group(1)
                        if value.startswith('"') and value.endswith('"'):
                            try:
                                value = str(json.loads(value))
                            except json.JSONDecodeError:
                                value = value[1:-1]
                        elif value.startswith("'") and value.endswith("'"):
                            value = value[1:-1].replace("''", "'")
                        if value:
                            user_aliases.append(value)
            merged_aliases = list(dict.fromkeys([citekey, *prev_aliases, *user_aliases]))
            if item.title and item.title not in merged_aliases:
                merged_aliases.append(item.title)
            alias_history[iid] = list(dict.fromkeys([citekey, *prev_aliases, *user_aliases]))

            rendered_md, user_notes = _render_card(
                item,
                item_id=iid,
                citekey=citekey,
                all_aliases=merged_aliases,
                topic_slugs=topic_slugs,
                synced_at=synced_at,
                existing_text=existing_text,
            )
            card_path.write_text(rendered_md, encoding="utf-8")
            cards_written += 1

            for p in item.collection_paths:
                cp = "/".join(p)
                by_collection.setdefault(cp, []).append((iid, citekey, item.title))
            for t in item.tags:
                by_tag.setdefault(t, []).append((iid, citekey, item.title))
            if not item.has_pdf or "zotbatch:needs-pdf" in item.tags:
                needs_pdf_list.append((iid, citekey, item.title))

            ann_text = "\n".join(f"{a.text} {a.comment}".strip() for a in item.annotations)
            aliases_text = " ".join(merged_aliases)
            tags_text = " ".join(item.tags)
            cols_text = " ".join("/".join(p) for p in item.collection_paths)
            rel_card = f"papers/{iid}.md"

            conn.execute(
                """
                INSERT INTO docs_meta (
                    item_id, zot_key, citekey, aliases_text, title, year,
                    tags_text, collections_text, abstract, annotations_text, user_notes, card_rel_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iid,
                    item.key,
                    citekey,
                    aliases_text,
                    item.title,
                    item.year,
                    tags_text,
                    cols_text,
                    item.abstract,
                    ann_text,
                    user_notes,
                    rel_card,
                ),
            )
            conn.execute(
                """
                INSERT INTO docs_fts (
                    item_id, title, aliases_text, tags_text, abstract, annotations_text, user_notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (iid, item.title, aliases_text, tags_text, item.abstract, ann_text, user_notes),
            )

        conn.commit()
    finally:
        conn.close()

    aliases_path.write_text(json.dumps(alias_history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Write topic MOCs
    for cp, slug in topic_slugs.items():
        rows = sorted(by_collection.get(cp, []), key=lambda r: r[1].lower())
        lines = [
            f"# Topic: {cp}",
            "",
            "- **Back to Index**: [[_index/MOC-Collections|All Collections]]",
            f"- **Items**: {len(rows)}",
            "",
        ]
        for iid, ck, title in rows:
            lines.append(f"- [[papers/{iid}|{ck} - {title}]]")
        (topics_dir / f"{slug}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Write global MOCs
    old_slugs = set(re.findall(r"\[\[topics/([^|\]]+)", previous_moc))
    current_slugs = set(topic_slugs.values())
    for stale_slug in old_slugs - current_slugs:
        stale_path = (topics_dir / f"{stale_slug}.md").resolve()
        if stale_path.parent == topics_dir.resolve() and stale_path.is_file():
            stale_path.unlink()
    col_moc = ["# Zotero Collections MOC", "", f"- **Synced at**: `{synced_at}`", ""]
    for cp in all_col_paths:
        slug = topic_slugs[cp]
        cnt = len(by_collection.get(cp, []))
        col_moc.append(f"- [[topics/{slug}|{cp}]] ({cnt})")
    (index_dir / "MOC-Collections.md").write_text("\n".join(col_moc) + "\n", encoding="utf-8")

    tag_moc = ["# Zotero Tags MOC", "", f"- **Synced at**: `{synced_at}`", ""]
    for tag in sorted(by_tag):
        tag_moc.append(f"## `{tag}` ({len(by_tag[tag])})")
        for iid, ck, title in sorted(by_tag[tag], key=lambda r: r[1].lower()):
            tag_moc.append(f"- [[papers/{iid}|{ck} - {title}]]")
        tag_moc.append("")
    (index_dir / "MOC-Tags.md").write_text("\n".join(tag_moc) + "\n", encoding="utf-8")

    pdf_moc = ["# Papers Needing PDF", "", f"- **Count**: {len(needs_pdf_list)}", ""]
    for iid, ck, title in sorted(needs_pdf_list, key=lambda r: r[1].lower()):
        pdf_moc.append(f"- [[papers/{iid}|{ck} - {title}]]")
    (index_dir / "MOC-Needs-PDF.md").write_text("\n".join(pdf_moc) + "\n", encoding="utf-8")

    validation = validate_vault(v_dir, s_dir)
    return {
        "vault_dir": str(v_dir),
        "state_dir": str(s_dir),
        "kb_sqlite": str(db_path),
        "aliases_json": str(aliases_path),
        "synced_at": synced_at,
        "cards_written": cards_written,
        "cards_updated_preserving_notes": cards_updated_preserving_notes,
        "topics_written": len(topic_slugs),
        "validation": validation,
    }


def _collect_valid_targets(vault_dir: Path, state_dir: Path) -> set[str]:
    """Build set of all resolvable wiki-link targets (paths, stems, and YAML aliases)."""
    valid: set[str] = set()
    for md in vault_dir.rglob("*.md"):
        rel_no_ext = md.relative_to(vault_dir).with_suffix("").as_posix()
        valid.add(rel_no_ext)
        valid.add(md.stem)

    aliases = _load_aliases(state_dir / "aliases.json")
    for iid, alias_list in aliases.items():
        valid.add(iid)
        valid.add(f"papers/{iid}")
        for a in alias_list:
            valid.add(a)
    return valid


def _extract_managed_slices(text: str) -> tuple[str, str]:
    """Return (managed_text, user_owned_text) for a paper card."""
    norm = text.replace("\r\n", "\n")
    _, body = _split_frontmatter(norm)

    managed_parts: list[str] = []
    for start_m, end_m in ((MANAGED_START, MANAGED_END), (ANNOTATIONS_START, ANNOTATIONS_END)):
        s = body.find(start_m)
        e = body.find(end_m)
        if s != -1 and e != -1 and e >= s:
            managed_parts.append(body[s : e + len(end_m)])

    user_text = _extract_user_notes(body)
    return "\n".join(managed_parts), user_text


def validate_vault(vault_dir: Path, state_dir: Path | None = None) -> dict[str, Any]:
    """Audit Vault integrity:
    - Broken links in MOCs or paper managed blocks -> ERROR (ok=False)
    - Unresolved future links in user reading notes -> HINT only (never ERROR)
    - Any .sqlite/.db file inside vault_dir -> ERROR
    """
    v_dir = vault_dir.resolve()
    s_dir = resolve_state_dir(v_dir, state_dir)
    valid_targets = _collect_valid_targets(v_dir, s_dir)

    errors: list[dict[str, str]] = []
    hints: list[dict[str, str]] = []

    # Rule 1: Zero sqlite files inside Obsidian vault
    for sqlite_file in list(v_dir.rglob("*.sqlite")) + list(v_dir.rglob("*.sqlite3")) + list(v_dir.rglob("*.db")):
        errors.append(
            {
                "type": "sqlite_inside_vault",
                "file": sqlite_file.relative_to(v_dir).as_posix(),
                "message": "SQLite index file found inside Obsidian Vault; move state_dir outside vault.",
            }
        )

    # Rule 2: Scoped broken-link check
    for md in sorted(v_dir.rglob("*.md")):
        rel = md.relative_to(v_dir).as_posix()
        text = md.read_text(encoding="utf-8")

        if rel.startswith("papers/"):
            managed_part, user_part = _extract_managed_slices(text)
            for match in WIKILINK_RE.finditer(managed_part):
                target = match.group(1).strip()
                if target not in valid_targets:
                    errors.append(
                        {
                            "type": "broken_managed_link",
                            "file": rel,
                            "target": target,
                            "message": f"Broken wiki-link [[{target}]] inside managed block of {rel}",
                        }
                    )
            for match in WIKILINK_RE.finditer(user_part):
                target = match.group(1).strip()
                if target not in valid_targets:
                    hints.append(
                        {
                            "type": "unresolved_user_link_hint",
                            "file": rel,
                            "target": target,
                            "message": f"User-owned note references uncreated note [[{target}]] (allowed in Obsidian).",
                        }
                    )
        else:
            # MOC / index / topics files are 100% tool-managed -> every broken link is an ERROR
            for match in WIKILINK_RE.finditer(text):
                target = match.group(1).strip()
                if target not in valid_targets:
                    errors.append(
                        {
                            "type": "broken_moc_link",
                            "file": rel,
                            "target": target,
                            "message": f"Broken wiki-link [[{target}]] in MOC file {rel}",
                        }
                    )

    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "hint_count": len(hints),
        "errors": errors,
        "hints": hints,
    }


def kb_overview(vault_dir: Path, *, state_dir: Path | None = None) -> dict[str, Any]:
    """L1 progressive disclosure: vault directory summary without loading paper bodies."""
    v_dir = vault_dir.resolve()
    s_dir = resolve_state_dir(v_dir, state_dir)
    db_path = s_dir / "kb.sqlite"
    if not db_path.is_file():
        raise FileNotFoundError(f"KB index not found at {db_path}. Run `zotbatch kb sync` first.")

    conn = sqlite3.connect(str(db_path))
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM docs_meta").fetchone()[0])
        rows = conn.execute("SELECT collections_text, tags_text FROM docs_meta").fetchall()
    finally:
        conn.close()

    col_counts: dict[str, int] = {}
    tag_counts: dict[str, int] = {}
    needs_pdf = 0
    for cols_s, tags_s in rows:
        for c in cols_s.split():
            col_counts[c] = col_counts.get(c, 0) + 1
        for t in tags_s.split():
            tag_counts[t] = tag_counts.get(t, 0) + 1
            if t == "zotbatch:needs-pdf":
                needs_pdf += 1

    return {
        "vault_dir": str(v_dir),
        "state_dir": str(s_dir),
        "total_papers": total,
        "needs_pdf_count": needs_pdf,
        "collections": [{"name": k, "count": v} for k, v in sorted(col_counts.items())],
        "top_tags": [{"tag": k, "count": v} for k, v in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]],
    }


def kb_search(
    vault_dir: Path,
    query: str,
    *,
    state_dir: Path | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """L2 progressive disclosure: FTS5 trigram search (>=3 chars) + parameterized LIKE fallback (<3 chars)."""
    v_dir = vault_dir.resolve()
    s_dir = resolve_state_dir(v_dir, state_dir)
    db_path = s_dir / "kb.sqlite"
    if not db_path.is_file():
        raise FileNotFoundError(f"KB index not found at {db_path}. Run `zotbatch kb sync` first.")

    cleaned_q = query.strip()
    if not cleaned_q:
        return {"query": query, "match_mode": "empty", "count": 0, "hits": []}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if len(cleaned_q) < 3:
            mode = "like_short_query"
            escaped_q = cleaned_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_pat = f"%{escaped_q}%"
            rows = conn.execute(
                """
                SELECT item_id, zot_key, citekey, title, year, card_rel_path,
                       substr(abstract || ' ' || annotations_text || ' ' || user_notes, 1, 220) AS snippet
                FROM docs_meta
                WHERE title LIKE ? ESCAPE '\\' OR aliases_text LIKE ? ESCAPE '\\' OR tags_text LIKE ? ESCAPE '\\'
                   OR abstract LIKE ? ESCAPE '\\' OR annotations_text LIKE ? ESCAPE '\\' OR user_notes LIKE ? ESCAPE '\\'
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, like_pat, like_pat, limit),
            ).fetchall()
        else:
            mode = "fts5_trigram"
            escaped = '"' + cleaned_q.replace('"', '""') + '"'
            rows = conn.execute(
                """
                SELECT m.item_id, m.zot_key, m.citekey, m.title, m.year, m.card_rel_path,
                       snippet(docs_fts, -1, '[', ']', '...', 18) AS snippet
                FROM docs_fts
                JOIN docs_meta m ON m.item_id = docs_fts.item_id
                WHERE docs_fts MATCH ?
                ORDER BY bm25(docs_fts)
                LIMIT ?
                """,
                (escaped, limit),
            ).fetchall()
    finally:
        conn.close()

    hits = [
        {
            "item_id": r["item_id"],
            "zot_key": r["zot_key"],
            "citekey": r["citekey"],
            "title": r["title"],
            "year": r["year"],
            "card_path": str((v_dir / r["card_rel_path"]).resolve()),
            "snippet": str(r["snippet"] or "").strip(),
        }
        for r in rows
    ]
    return {"query": query, "match_mode": mode, "count": len(hits), "hits": hits}


def kb_read(
    vault_dir: Path,
    identifier: str,
    *,
    state_dir: Path | None = None,
    section: str = "all",
) -> dict[str, Any]:
    """L3 progressive disclosure: read a single paper card by Item Key or any historical Citekey alias."""
    v_dir = vault_dir.resolve()
    s_dir = resolve_state_dir(v_dir, state_dir)

    target_id = identifier.strip()
    papers_dir = (v_dir / "papers").resolve()
    if any(sep in target_id for sep in ("/", "\\")) or ".." in target_id or re.match(r"^[A-Za-z]:", target_id):
        raise ValueError("Paper identifier must be a single Zotero key or alias, not a path")
    card_path = (papers_dir / f"{target_id}.md").resolve()
    if not card_path.is_relative_to(papers_dir):
        raise ValueError("Resolved paper path escapes the vault papers directory")

    if not card_path.is_file():
        aliases = _load_aliases(s_dir / "aliases.json")
        for iid, alias_list in aliases.items():
            if target_id == iid or target_id in alias_list:
                if any(sep in iid for sep in ("/", "\\")) or ".." in iid or re.match(r"^[A-Za-z]:", iid):
                    raise ValueError("Alias index contains a path-like item identifier")
                candidate = (papers_dir / f"{iid}.md").resolve()
                if not candidate.is_relative_to(papers_dir):
                    raise ValueError("Resolved alias path escapes the vault papers directory")
                if candidate.is_file():
                    target_id = iid
                    card_path = candidate
                    break

    if not card_path.is_file():
        raise FileNotFoundError(f"Paper card '{identifier}' not found in {v_dir / 'papers'}")

    full_text = card_path.read_text(encoding="utf-8")
    managed_text, user_notes = _extract_managed_slices(full_text)

    if section == "managed":
        content = managed_text
    elif section == "notes":
        content = user_notes
    else:
        content = full_text

    return {
        "item_id": target_id,
        "card_path": str(card_path.resolve()),
        "section": section,
        "content": content,
    }
