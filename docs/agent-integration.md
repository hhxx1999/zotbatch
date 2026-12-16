# AI Agent & MCP Integration Guide

`zotbatch` is engineered as an **Agent-First** tool with three integration surfaces:

## 1. CLI JSON Contract

For commands that support `--json`, request structured output and check the exit code:

- `0`: Completed cleanly with zero failures or review warnings.
- `2`: Partial completion — one or more items are `needs_review` or `failed`. Parse `summary` and `results` from stdout JSON.
- `1`: Fatal CLI, file-not-found, or backend connectivity error (`{"error": "..."}`).

Recommended agent workflow:
1. `zotbatch status --json`
2. `zotbatch run "<dir>" --mode stored --json` (safe dry-run by default)
3. Present `summary` and any `needs_review` items to the user
4. `zotbatch run "<dir>" --execute --backend bridge --mode stored --resume --json`

## 2. Built-in Stdio MCP Server

Start with `zotbatch mcp` (supports both newline-delimited JSON-RPC and `Content-Length` framing).

### Exposed Tools (17)

| Tool | Purpose | Safety Default |
| :--- | :--- | :--- |
| `zotbatch_status` | Check Zotero Local API, Connector, and Bridge health | Read-only |
| `zotbatch_scan` | Recursively scan PDFs and return SHA-256 + identifier hints | Read-only |
| `zotbatch_plan` | Full dry-run (`scan` + `resolve` + dedup) and optional plan save | Read-only |
| `zotbatch_import` | Execute a saved `plan.json` via `bridge`, `connector`, or `bibtex` | `dry_run: true` by default |
| `zotbatch_rollback` | Move a batch (`zotbatch:batch-<id>`) to Zotero Trash via Bridge | `dry_run: true` by default |
| `zotbatch_library_query` | Query collections, items, attachments and optional PDF annotations | Read-only |
| `zotbatch_library_health` | Audit collections, tags, possible duplicates and missing PDFs | Read-only |
| `zotbatch_search` | Search OpenAlex, CrossRef and arXiv | Read-only |
| `zotbatch_fetch` | Resolve references and plan or import papers with open-access PDFs where available | `dry_run: true` by default |
| `zotbatch_organize_plan` | Preview collection and tag changes | Read-only |
| `zotbatch_organize_apply` | Preview or apply collection changes from `proposal_path` | `execute=false`, `allow_move=false` |
| `zotbatch_organize_undo` | Restore a `snapshot_id` immediately | `force=false`, no preview |
| `zotbatch_kb_sync` | Sync Zotero records to a Markdown vault and external search index | Read-only for Zotero, writes local files |
| `zotbatch_kb_overview` | Summarize the vault | Read-only |
| `zotbatch_kb_search` | Search the local knowledge base | Read-only |
| `zotbatch_kb_read` | Read a card by item key or alias | Read-only |
| `zotbatch_kb_validate` | Check managed links and state directory isolation | Read-only |

### Collection workflow

1. Run `zotbatch organize plan proposals.json` or pass the proposal array to `zotbatch_organize_plan` to review the live diff.
2. Run `zotbatch organize apply proposals.json --json` or call `zotbatch_organize_apply` with `proposal_path` pointing to the original file. This local preview sends no requests. Reject tag changes. Removals require `--allow-move` or `allow_move=true` even in preview.
3. Show the operations and obtain user confirmation before adding `--execute` or `execute=true`. Record `snapshotId`. Keep the same key for retries. An explicit `idempotency_key` overrides the default hash.
4. After separate confirmation, `zotbatch organize undo <snapshotId>` or `zotbatch_organize_undo` writes immediately. Inspect `restored` and `conflicts` together. Obtain approval before overwriting newer edits with `--force` or `force=true`.

For these two write tools, parse the JSON text even when `isError` is true. CLI exit 2 covers validation, HTTP 400/404/409/422 and unforced conflicts. Exit 1 covers connectivity, authentication and server errors. A history warning leaves a successful apply at exit 0. Snapshots expire after a restart or eviction from the 500-entry cache. Only Bridge HTTP and Python `BridgeClient.create_item` support `items/create`.

## 3. Agent Skill (`SKILL.md`)

Copy `skill/zotbatch/SKILL.md` into your agent's skills directory (Claude Code, WorkBuddy, Antigravity, Cursor) so the agent automatically follows the dry-run → review → execute → rollback safety protocol.
