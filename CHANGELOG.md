# Changelog

All notable changes to `zotbatch` will be documented in this file.

## [0.1.0] - 2026-12-09

### Added
- Core Python CLI (`scan`, `resolve`, `plan`, `import`, `rollback`, `run`, `report`, `status`, `mcp`) with deterministic JSON output and exit codes (`0`/`2`/`1`).
- PDF extractor supporting PyMuPDF (`fitz`) and `pypdf` with DOI, arXiv, PMID, ISBN, Chinese academic markers, scanned-PDF detection, and safe external OCR command hook.
- Multi-source metadata waterfall: CrossRef, OpenAlex (DOI + fuzzy EN/ZH search), arXiv, PubMed, built-in EN/ZH heuristics, and opt-in OpenAI-compatible LLM fallback.
- Dry-run deduplication planner checking both in-batch fingerprints and Zotero 7/8 read-only Local API.
- Three pluggable backends: lightweight `zotbatch-bridge.xpi` (nested collections + `stored`/`linked` attachments + Trash rollback), zero-plugin Local Connector, and portable BibTeX + manifest export.
- JSONL checkpointing (`--resume`), Markdown/CSV/JSON reporting, pure-Python stdio MCP server, and Agent `SKILL.md`.
- Bilingual READMEs, architecture & MCP docs, GitHub Actions CI, and comprehensive offline test suite.
