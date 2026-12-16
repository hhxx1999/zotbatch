---
name: zotbatch
description: Batch import PDFs, inspect Zotero 7+ libraries, search open scholarly APIs (OpenAlex/CrossRef/arXiv), fetch legal OA PDFs, preview, apply and undo collection changes, and project Zotero into an Obsidian-compatible Markdown knowledge base with Chinese FTS5 trigram search. Use when the user asks to bulk import PDFs into Zotero, query Zotero collections/annotations, fetch papers by DOI/title/topic, audit Zotero library health, plan Zotero organization, or sync/search a Zotero Obsidian knowledge base. Do not use for direct zotero.sqlite edits, bypassing paywalls, or running unapproved organize writes.
---

# ZotBatch (v0.5.0) — Agent-First Zotero 7+ CLI & MCP Bridge

## Core Safety Rules
1. **Never edit `zotero.sqlite` directly.** Use `zotbatch` CLI or MCP only.
2. **Dry-run first.** `zotbatch run`, `zotbatch fetch`, and MCP `zotbatch_import` / `zotbatch_fetch` default to `dry_run=true`.
3. **Confirm organization writes.** Preview collections with `organize apply` (offline dry-run). Require explicit user confirmation before `--execute` (MCP `execute=true`) or immediate `organize undo`. Removals need `--allow-move` even in previews. Apply rejects tag changes. Only Bridge HTTP and Python `BridgeClient.create_item` expose `items/create`. Let the client discover the port and token from `~/.zotbatch/bridge-token.json`.
4. **Strict dedup & legal OA only.** Only exact DOI/arXiv/SHA-256 auto-skips; title-similar items are flagged `possible_duplicate` (never auto-merged). Paywalled items receive tag `zotbatch:needs-pdf`. Never enable `ZOTBATCH_PDF_HOOK` without explicit user `--allow-pdf-hook` and `ZOTBATCH_PDF_HOOK_ALLOWLIST`.
5. **Respect Field-Level SoT.** In the Obsidian KB vault (`papers/<ITEM_KEY>.md`), Zotero owns managed blocks & `zot_*` YAML; user/Agent reading notes outside managed blocks are never overwritten. Keep KB `state_dir` strictly outside the vault (`<vault>/../.zotbatch-kb`).

## Workflow Routing

1. **Connectivity check**: `zotbatch status --json` (or MCP `zotbatch_status`).
2. **Batch import local PDFs**: `zotbatch run "<PDF_DIR>" --mode stored|linked --json` → review → `--execute --backend bridge|connector|bibtex --resume`.
3. **Inspect Zotero & taxonomy health (read-only)**:
   - `zotbatch library collections --json` / `zotbatch library list --query "..." --json`
   - `zotbatch library health --json`
4. **Search & fetch papers by DOI / title / topic**:
   - `zotbatch search "<query>" --limit 10 -o candidates.json --json`
   - `zotbatch fetch --from-file candidates.json --json` (dry-run) → confirm → `--execute --backend connector|bibtex|bridge`
5. **Organize collections**
   - Review the live diff with `zotbatch organize plan proposals.json --json`.
   - Preview the original file with `zotbatch organize apply proposals.json --json`.
   - After confirmation, run `zotbatch organize apply proposals.json --execute --json` and retain `snapshotId`.
   - If requested and confirmed, run `zotbatch organize undo <snapshotId> --json`. Inspect conflicts before requesting permission for `--force`. Restarting Zotero or the plugin clears snapshots.
6. **Obsidian Knowledge Base (3-tier progressive disclosure)**:
   - Sync: `zotbatch kb sync "<VAULT_DIR>" --json` (state defaults to `<VAULT_DIR>/../.zotbatch-kb`)
   - L1 Overview: `zotbatch kb overview "<VAULT_DIR>" --json`
   - L2 Search (FTS5 trigram + <3-char CJK LIKE): `zotbatch kb query "<VAULT_DIR>" "<query>" --json`
   - L3 Read card: `zotbatch kb read "<VAULT_DIR>" "<ITEM_KEY_OR_ALIAS>" --section all|managed|notes --json`
   - Audit links: `zotbatch kb validate "<VAULT_DIR>" --json`

### Local workflows (v0.2+ / v0.3)

- `zotbatch web --plan plan.json --host 127.0.0.1 --port 0` opens a local review server. Export writes only `plan.reviewed.json` and never imports into Zotero.
- `zotbatch watch --dir ./papers --once` polls once and queues new PDFs without importing them.
- `zotbatch cn import --source cnki --file x.ris --out candidates.json` parses a local export offline. Use `--source wanfang` for Wanfang.

Find examples and all 17 MCP tools in [references/m1-commands.md](./references/m1-commands.md).

## Exit Codes
- `0`: Clean success.
- `2`: Partial / warnings (`needs_review`, `failed`, `truncated`, invalid proposals, blocked moves, undo conflicts, or managed/MOC link errors).
- `1`: Fatal CLI, security policy, or SQLite/connectivity error.
