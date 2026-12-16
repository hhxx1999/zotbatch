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

### Exposed Tools (15)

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
| `zotbatch_kb_sync` | Sync Zotero records to a Markdown vault and external search index | Read-only for Zotero, writes local files |
| `zotbatch_kb_overview` | Summarize the vault | Read-only |
| `zotbatch_kb_search` | Search the local knowledge base | Read-only |
| `zotbatch_kb_read` | Read a card by item key or alias | Read-only |
| `zotbatch_kb_validate` | Check managed links and state directory isolation | Read-only |

Only the Bridge HTTP API exposes `POST /v1/items/create`, `POST /v1/organize/apply` and `POST /v1/organize/undo`. Neither the CLI nor MCP exposes these three operations. For organization, use `zotbatch organize plan` or `zotbatch_organize_plan` to preview changes.

## 3. Agent Skill (`SKILL.md`)

Copy `skill/zotbatch/SKILL.md` into your agent's skills directory (Claude Code, WorkBuddy, Antigravity, Cursor) so the agent automatically follows the dry-run → review → execute → rollback safety protocol.
