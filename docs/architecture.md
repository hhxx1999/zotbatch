# Architecture Overview

## Design Principles

1. **Never touch `zotero.sqlite` directly**: Direct SQLite writes risk database locking, corrupted sync versions, and broken full-text indexes. All mutations go through official Zotero JS APIs (via `zotbatch-bridge.xpi`), Zotero's native local Connector (`127.0.0.1:23119/connector`), or portable BibTeX export.
2. **Deterministic, inspectable pipeline**: Every stage (`scan`, `resolve`, `plan`, `import`, `report`) reads and emits versioned UTF-8 JSON (`schema_version: "1.0"`). Humans and AI agents can inspect, filter, or edit intermediate files before mutating Zotero.
3. **Graceful degradation across PDF quality**: Clean English DOI papers hit CrossRef/OpenAlex (`confidence >= 0.93`); arXiv/PubMed hit their native APIs; Chinese journals, theses, and industry reports fall back to heuristic first-page/filename extraction and optional OpenAI-compatible LLM / OCR hooks.
4. **Idempotency & reversibility**: Every executed batch writes an append-only JSONL checkpoint (`--resume`) and tags created items with `zotbatch:batch-<id>` so `zotbatch rollback <batch_id>` can cleanly move them to Zotero Trash.

## Module Map

| Module | Responsibility |
| :--- | :--- |
| `zotbatch/pdf_extract.py` | Leading-page text & metadata extraction (`pymupdf` -> `pypdf`), identifier regexes (DOI/arXiv/PMID/ISBN/CNKI hints), scanned-PDF detection, safe `shlex` OCR hook |
| `zotbatch/scanner.py` | Recursive directory traversal, SHA-256 content hashing, relative folder -> nested collection mapping |
| `zotbatch/providers.py` | Multi-source waterfall resolver with injectable HTTP transports (CrossRef, OpenAlex, arXiv, PubMed, EN/ZH heuristic, opt-in LLM) |
| `zotbatch/providers_cn.py` | Parses local CNKI and Wanfang bibliography exports into candidates offline |
| `zotbatch/zotero_local.py` | Read-only Zotero 7/8 Local API client (`127.0.0.1:23119/api/`) for deduplication index and health checks |
| `zotbatch/planner.py` | Deduplication gate (in-batch + Zotero library) & confidence review threshold producing `ImportPlan` |
| `zotbatch/importers/` | `BaseImporter` + `CheckpointStore` + `BridgeImporter` / `ConnectorImporter` / `BibtexImporter` |
| `zotbatch/importers/bridge.py` | Delegates PDF import and batch rollback requests to the shared Bridge client. |
| `zotbatch/importers/bridge_client.py` | Discovers the URL (explicit, environment, token-file port, then 23120) and Bearer token. Provides `create_item`, `organize_apply` and `organize_undo`. |
| `zotbatch/organizer.py` | Shares proposal validation, operation mapping, idempotency keys, apply history and undo conflict reporting across CLI and MCP. |
| `zotbatch/web.py` | Serves the local plan review page and exports `plan.reviewed.json` without importing into Zotero |
| `zotbatch/watch.py` | Polls a directory for PDFs, deduplicates by SHA-256 and records queue state in JSONL |
| `zotbatch/mcp_server.py` | Zero-dependency JSON-RPC 2.0 stdio MCP server exposing **17** structured tools |
| `zotero-bridge/` | Zotero 7/8+ plugin with 7 loopback routes. Health check via `GET /health`. Bearer-authenticated writes via `POST /v1/collections/ensure`, `POST /v1/items/create`, `POST /v1/organize/apply`, `POST /v1/organize/undo`, `POST /v1/items/import` and `POST /v1/batches/rollback`. |

The plugin tries ports `23120`, `23121` and `23122` on `127.0.0.1` in order. It records the bound `port` and Bearer token in `~/.zotbatch/bridge-token.json`. Writes use the official Zotero JavaScript API. Metadata-only creation is available over HTTP and through Python `BridgeClient.create_item`. For the unchanged XPI 0.4.0, pass one nested path such as `collection_path=[["Lab", "Reading"]]`. The client sends `collectionPath=["Lab", "Reading"]`. Multiple paths are unsupported.

`zotbatch organize plan` reads the library. `zotbatch organize apply` previews the original proposals offline and requires `--execute` to write. The default key hashes compact, sorted UTF-8 JSON containing `allowMove` and `operations`. The Bridge caches successful responses with the last 500 in-memory snapshots. `zotbatch organize undo` restores memberships immediately and may restore some items while reporting others as conflicts. Undo leaves the replay key intact. The local history file records snapshot IDs and hashes and cannot restore evicted snapshots.
