# AI Agent & MCP Integration Guide

`zotbatch` is engineered as an **Agent-First** tool with three integration surfaces:

## 1. CLI JSON Contract

Every subcommand accepts `--json` and returns deterministic exit codes:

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

### Exposed Tools

| Tool | Purpose | Safety Default |
| :--- | :--- | :--- |
| `zotbatch_status` | Check Zotero Local API, Connector, and Bridge health | Read-only |
| `zotbatch_scan` | Recursively scan PDFs and return SHA-256 + identifier hints | Read-only |
| `zotbatch_plan` | Full dry-run (`scan` + `resolve` + dedup) and optional plan save | Read-only |
| `zotbatch_import` | Execute a saved `plan.json` via `bridge`, `connector`, or `bibtex` | `dry_run: true` by default |
| `zotbatch_rollback` | Move a batch (`zotbatch:batch-<id>`) to Zotero Trash via Bridge | `dry_run: true` by default |

## 3. Agent Skill (`SKILL.md`)

Copy `skill/zotbatch/SKILL.md` into your agent's skills directory (Claude Code, WorkBuddy, Antigravity, Cursor) so the agent automatically follows the dry-run → review → execute → rollback safety protocol.
