# ZotBatch (v0.5.0) CLI & MCP Reference

## State Directories
- `~/.zotbatch/`: Global Bridge plugin runtime state (`bridge-token.json`, `bridge-idempotency.json`).
- `Path.cwd()/.zotbatch` (or `--work-dir`): Per-batch import plans, checkpoints, and reports.
- `<vault>/../.zotbatch-kb` (or `--state-dir`): KB Vault derived state (`kb.sqlite`, `aliases.json`). Must remain outside the Obsidian Vault root.

## CLI Commands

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
- Items without an OA PDF receive the `zotbatch:needs-pdf` tag. Use `connector` or `bibtex` for metadata-only records. Bridge PDF imports require a local PDF and report `deferred_no_pdf` when it is missing. The plugin supports `POST /v1/items/create` over HTTP, but neither the CLI nor MCP calls it.
- Opt-in Hook requires both `--allow-pdf-hook` and `ZOTBATCH_PDF_HOOK_ALLOWLIST`.

### 3. Organize collections
```bash
zotbatch organize plan proposals.json --markdown diff.md --json
zotbatch organize apply proposals.json --json
# After user confirmation
zotbatch organize apply proposals.json --execute --json
# Only if the user confirms undo, substitute the returned snapshotId
zotbatch organize undo "$SNAPSHOT_ID" --json
```
Proposal JSON format:
```json
{
  "proposals": [
    {
      "item_key": "AB12CD34",
      "add_collections": [["Research", "LLM"]],
      "remove_collections": [],
      "add_tags": [],
      "remove_tags": [],
      "rationale": "Core architecture paper"
    }
  ]
}
```

Use the original proposal file (or a bare list) for both plan and apply. Plan reads the library. Apply previews offline, skips entries without collection changes and rejects tags or an empty operation set. Removals require `--allow-move` on both preview and execution. Use `--bridge-url` and `--bridge-token` only to override discovery on a trusted Bridge.

By default, apply hashes the normalized operations and move flag. Use `--idempotency-key` for a distinct intent, including reapplying after undo. Retries with the same key replay the cached result while its snapshot exists. Successful executions append to `~/.zotbatch/organize-history.jsonl`. History errors only add warnings. Snapshots live in plugin memory (last 500, cleared on restart). Undo writes immediately. Inspect both restored items and conflicts before authorizing `--force`, which can overwrite subsequent edits.

Exit 0 means success, dry-run or replay. Exit 2 covers invalid input, HTTP 400/404/409/422 or unforced undo conflicts. Exit 1 covers connection failures, timeouts, HTTP 401/403 and server errors.

### 4. Obsidian-Compatible Knowledge Base & FTS5 Trigram Search
```bash
zotbatch kb sync ./my-vault --state-dir ./my-vault-state --json
zotbatch kb overview ./my-vault --state-dir ./my-vault-state --json
zotbatch kb query ./my-vault "强化学习" --state-dir ./my-vault-state --json
zotbatch kb query ./my-vault "强化" --state-dir ./my-vault-state --json
zotbatch kb read ./my-vault AB12CD34 --section notes --json
zotbatch kb validate ./my-vault --json
```

### 5. Batch Operations and Local Workflows (v0.2+ / v0.3)

| Task | Example | Effect |
| :--- | :--- | :--- |
| Check connectivity | `zotbatch status --json` | Checks the Local API, Connector and Bridge. |
| Preview a batch | `zotbatch run ./papers --mode stored --json` | Scans, resolves and plans. After review, add `--execute --backend bridge --resume` to import. |
| Review a plan | `zotbatch web --plan plan.json --host 127.0.0.1 --port 0` | Serves a local page on a free port. Export saves `plan.reviewed.json` beside the original without importing. |
| Queue PDFs | `zotbatch watch --dir ./papers --once` | Polls once and queues new PDFs. Omit `--once` to keep polling. |
| Parse local references | `zotbatch cn import --source cnki --file x.ris --out candidates.json` | Parses offline without importing. Use `--source wanfang` for Wanfang exports. |
| Preview rollback | `zotbatch rollback <batch_id> --dry-run --json` | Lists matches. Removing `--dry-run` moves matching items to Zotero Trash via Bridge. |

## MCP Tools (`zotbatch mcp`)

The stdio server exposes 17 tools.

- Batch operations: `zotbatch_status`, `zotbatch_scan`, `zotbatch_plan`, `zotbatch_import`, `zotbatch_rollback`
- Library inspection: `zotbatch_library_query`, `zotbatch_library_health`
- Discovery and retrieval: `zotbatch_search`, `zotbatch_fetch`
- Organization tools include `zotbatch_organize_plan`, `zotbatch_organize_apply` and `zotbatch_organize_undo`.
- Knowledge base: `zotbatch_kb_sync`, `zotbatch_kb_overview`, `zotbatch_kb_search`, `zotbatch_kb_read`, `zotbatch_kb_validate`

MCP import, rollback and fetch default to `dry_run: true`. The CLI `rollback` command requires an explicit `--dry-run` for previews.

Pass `proposal_path` to MCP apply. Both `execute` and `allow_move` default to false. Require user confirmation before setting `execute=true`. Optional `idempotency_key` overrides the hash. Undo takes `snapshot_id` and optional `force` (default false). Both accept `bridge_url` and `bridge_token`. Check `isError` and parse the JSON text. Metadata-only creation stays on Bridge HTTP and the Python client.
