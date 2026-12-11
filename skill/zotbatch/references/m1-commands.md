# ZotBatch M1 (v0.1.5) CLI & MCP Reference

## State Directories
- `~/.zotbatch/`: Global Bridge plugin runtime state (`bridge-token.json`, `bridge-idempotency.json`).
- `Path.cwd()/.zotbatch` (or `--work-dir`): Per-batch import plans, checkpoints, and reports.
- `<vault>/../.zotbatch-kb` (or `--state-dir`): KB Vault derived state (`kb.sqlite`, `aliases.json`). Must remain outside the Obsidian Vault root.

## M1 CLI Commands

### 1. Read-Only Zotero Library Inspection
```bash
zotbatch library collections --json
zotbatch library list --collection "AI" --tag "review" --query "attention" --json
zotbatch library health --json
```

### 2. Multi-Source Discovery & Legal OA Fetch
```bash
zotbatch search "electrochemical CO2 reduction" --limit 10 --year-from 2022 -o search.json --json
zotbatch fetch "10.1038/s41586-021-03819-2" "1706.03762" --json
zotbatch fetch --from-file search.json --execute --backend connector --json
```
- Paywalled items without OA PDF receive tag `zotbatch:needs-pdf` (metadata-only write supported via `connector` or `bibtex`; `bridge` marks them `deferred_no_pdf` until M2 adds `/v1/items/create`).
- Opt-in Hook requires both `--allow-pdf-hook` and `ZOTBATCH_PDF_HOOK_ALLOWLIST`.

### 3. Read-Only Organize Diff Planning (M1)
```bash
zotbatch organize plan proposals.json --markdown diff.md --json
zotbatch organize plan proposals.json --allow-move --json
```
Proposal JSON format:
```json
{
  "proposals": [
    {
      "item_key": "AB12CD34",
      "add_collections": [["Research", "LLM"]],
      "remove_collections": [],
      "add_tags": ["topic:transformer"],
      "remove_tags": [],
      "rationale": "Core architecture paper"
    }
  ]
}
```

### 4. Obsidian-Compatible Knowledge Base & FTS5 Trigram Search
```bash
zotbatch kb sync ./my-vault --state-dir ./my-vault-state --json
zotbatch kb overview ./my-vault --state-dir ./my-vault-state --json
zotbatch kb query ./my-vault "强化学习" --state-dir ./my-vault-state --json
zotbatch kb query ./my-vault "强化" --state-dir ./my-vault-state --json
zotbatch kb read ./my-vault AB12CD34 --section notes --json
zotbatch kb validate ./my-vault --json
```

## MCP Tools (`zotbatch mcp`)
- v0.1 preserved: `zotbatch_status`, `zotbatch_scan`, `zotbatch_plan`, `zotbatch_import`, `zotbatch_rollback`
- M1 added: `zotbatch_library_query`, `zotbatch_library_health`, `zotbatch_search`, `zotbatch_fetch`, `zotbatch_organize_plan`, `zotbatch_kb_sync`, `zotbatch_kb_overview`, `zotbatch_kb_search`, `zotbatch_kb_read`, `zotbatch_kb_validate`
- Deliberately absent in M1: `zotbatch_organize_apply`, `zotbatch_organize_undo`, `zotbatch_items_create`.
