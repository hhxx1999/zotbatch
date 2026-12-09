# Changelog

All notable changes to `zotbatch` will be documented in this file.

## [0.1.1] - 2026-12-09

### Fixed
- **Duplicate detection could silently under-report**: `fetch_dedup_index` stopped after 20 pages (2 000 items) while the plan still reported `zotero_checked: true`. Pagination now runs to the end of the library; any cap is surfaced through `zotero_index_truncated`, `zotero_indexed_items` and `dedup_warnings`, and the Markdown plan prints a warning block.
- **Import was at-least-once, not idempotent**: a lost HTTP response after `item.saveTx()` re-created the item on `--resume`. Every import now carries `<batchTag>:<sha256>`, the Bridge persists the mapping to `~/.zotbatch/bridge-idempotency.json`, and a replay returns the original keys with `duplicate: true`.
- **Half-imported items on attachment failure**: if linking/copying the PDF failed after the parent item was saved, the item stayed in the library. The Bridge now trashes the just-created item and answers `rolledBack: true`.
- Repository metadata (`pyproject.toml`, `CONTRIBUTING.md`, plugin `manifest.json`, and the CrossRef/OpenAlex User-Agent) pointed at an unrelated repository.

### Added
- Node test suite for the Zotero Bridge plugin (`node --test zotero-bridge/test/bridge.test.js`) covering auth, nested collections, idempotent replay, transactional rollback and rollback-tag validation.
- `SECURITY.md` with a disclosure policy for the loopback Bridge and its token file.
- Deterministic `.xpi` packaging (fixed timestamps and compression) so the published fingerprint can be reproduced, plus `docs/releasing.md` and a tag-triggered release workflow.

## [0.1.0] - 2026-12-09

### Added
- Core Python CLI (`scan`, `resolve`, `plan`, `import`, `rollback`, `run`, `report`, `status`, `mcp`) with deterministic JSON output and exit codes (`0`/`2`/`1`).
- PDF extractor supporting PyMuPDF (`fitz`) and `pypdf` with DOI, arXiv, PMID, ISBN, Chinese academic markers, scanned-PDF detection, and safe external OCR command hook.
- Multi-source metadata waterfall: CrossRef, OpenAlex (DOI + fuzzy EN/ZH search), arXiv, PubMed, built-in EN/ZH heuristics, and opt-in OpenAI-compatible LLM fallback.
- Dry-run deduplication planner checking both in-batch fingerprints and Zotero 7/8 read-only Local API.
- Three pluggable backends: lightweight `zotbatch-bridge.xpi` (nested collections + `stored`/`linked` attachments + Trash rollback), zero-plugin Local Connector, and portable BibTeX + manifest export.
- JSONL checkpointing (`--resume`), Markdown/CSV/JSON reporting, pure-Python stdio MCP server, and Agent `SKILL.md`.
- Bilingual READMEs, architecture & MCP docs, GitHub Actions CI, and comprehensive offline test suite.
