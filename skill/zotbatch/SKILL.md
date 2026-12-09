---
name: zotbatch
description: Batch import local literature PDFs (English, Chinese, arXiv, no-DOI, scanned) into Zotero 7/8+ with dry-run deduplication, nested collection mapping, Stored/Linked attachments, JSON/Markdown audit reports, and batch rollback. Use when the user asks to bulk import PDFs into Zotero, organize a folder of papers into Zotero collections, deduplicate PDFs before importing, or troubleshoot Zotero batch ingestion. Do not use for single-paper translation, citation style formatting inside Word, or directly editing zotero.sqlite.
---

# ZotBatch — Agent-First Zotero 7/8+ Batch PDF Importer

## Core Safety Rules
1. **Never edit `zotero.sqlite` directly.** Always write via `zotbatch` backends (`bridge`, `connector`, or `bibtex`).
2. **Dry-run first.** Always run `zotbatch run <dir> --json` (which defaults to dry-run) or `scan -> resolve -> plan` before passing `--execute`.
3. **Inspect `needs_review` items.** Surface low-confidence or scanned PDFs to the user before importing them with `--include-review`.
4. **Preserve rollback traceability.** Record the returned `batch_id` (`zotbatch:batch-<id>`) so the user can revert cleanly via `zotbatch rollback <batch_id>`.

## Standard Workflow

### Step 1: Check Zotero Connectivity
```bash
zotbatch status --json
```
- If `zotbatch_bridge.reachable` is `true`: use `--backend bridge` (full support for nested collections, `stored` + `linked` modes, and rollback).
- If only `zotero_connector.reachable` is `true` and user wants `stored` mode: use `--backend connector`.
- If Zotero is offline or user wants portable review: use `--backend bibtex`.

### Step 2: Dry-Run Plan & Dedup Preview
```bash
zotbatch run "<PDF_DIR>" \
  --mode stored \
  --root-collection "Inbox/Batch" \
  --json
```
Optional flags:
- `--mode linked` (for WebDAV / OneDrive / Jianguoyun linked folders — requires `bridge` or `bibtex`)
- `--offline` (disable online CrossRef/OpenAlex/arXiv/PubMed lookups)
- `--llm` (enable opt-in OpenAI-compatible LLM extraction for no-DOI/Chinese/scanned PDFs when `ZOTBATCH_LLM_BASE_URL` and `ZOTBATCH_LLM_API_KEY` are set)

### Step 3: Execute After User Confirmation
```bash
zotbatch run "<PDF_DIR>" \
  --execute \
  --backend bridge \
  --mode stored \
  --root-collection "Inbox/Batch" \
  --resume \
  --json
```

### Step 4: Rollback (If Needed)
```bash
zotbatch rollback <batch_id> --dry-run --json
zotbatch rollback <batch_id> --json
```

## Exit Codes
- `0`: All actionable items succeeded with zero failures or review warnings.
- `2`: Completed with partial warnings (`needs_review` or `failed` items present — inspect JSON report).
- `1`: Fatal CLI, file, or backend connectivity error.
