# Changelog

All notable changes to `zotbatch` will be documented in this file.

> **Independent versioning policy**: Python package (`pyproject.toml` / `zotbatch.__version__`) and the AGPL-3.0-or-later Zotero Bridge XPI (`zotero-bridge/manifest.json`) evolve independently when an iteration introduces no XPI changes.

## [0.5.0] - 2026-12-16

### Added
- CLI `organize apply` previews collection changes offline by default. Use `--execute` to apply and `organize undo` to restore a snapshot with conflict reporting.
- MCP adds `zotbatch_organize_apply` and `zotbatch_organize_undo`, bringing the total to 17 tools.
- Python `BridgeClient` exposes `create_item`, `organize_apply` and `organize_undo`. Metadata-only creation remains outside the CLI and MCP.
- Apply computes a deterministic idempotency key unless overridden and logs successful executions to `~/.zotbatch/organize-history.jsonl`.

### Changed
- Python advances to 0.5.0. The independently versioned Bridge XPI stays at 0.4.0 with the same HTTP protocol.

## [0.4.0] - 2026-12-15

### Removed
- **Breaking change.** Removed the `zotbatch echemdb` subcommand and the `pyyaml` core dependency. The adapter moved to [electrochem-verify](https://github.com/hhxx1999/electrochem-verify) v0.3.0. Install `electrochem-verify[echemdb]` and use `python -m diagnose.echemdb convert` or `python -m diagnose.echemdb pair`.

### Fixed
- [Bridge PR #4](https://github.com/hhxx1999/zotbatch/pull/4) merged after the v0.3.0 release. Organize writes are atomic and retries are idempotent. The Bridge validates item creation and collection removals before writing, and the client discovers the port the Bridge actually uses.

## [0.3.0] - 2026-12-14

### Added (M2 batch: bridge write endpoints, local Web review page, folder watch, CNKI/Wanfang metadata import, echemDB connector)
- **Bridge write endpoints** (`zotero-bridge/bridge-server.js`): `POST /v1/items/create`, `POST /v1/organize/apply`, `POST /v1/organize/undo`; Bearer-token authenticated; `apply` refuses removals unless `allowMove: true`; `undo` compares against the recorded snapshot and reports conflicts; items are created through the official Zotero JS API (never writing `zotero.sqlite`). Node bridge tests extended to 16 cases.
- **Local Web review page** (`zotbatch web --plan plan.json --host 127.0.0.1 --port 0`): stdlib-only table to adjust collection paths / skip rows and export `plan.reviewed.json`; source plan untouched; POST requires same-origin `Origin` header and rejects invalid JSON with 400.
- **Watch folder** (`zotbatch watch --dir ... --once|--interval N`): polls local PDFs, records queued rows in an append-only JSONL state file (path/sha256/size/mtime/status), dedups identical content, ignores non-PDF; `--execute` passes queued files to the existing `run` pipeline.
- **CNKI / Wanfang local bibliography import** (`zotbatch cn import --source cnki|wanfang --file ...`): parses locally exported `.ris` / numbered `[J]` text into candidates with `needs_pdf: true`; never contacts CNKI/Wanfang.
- **echemDB connector** (`zotbatch echemdb convert|pair`): converts echemDB CSV+YAML entries into `A.csv`/`meta.json`/`manifest.json` (and `B.csv` for pairs) for `electrochem-verify` LSV diagnosis; refuses to overwrite existing output.
- New dependency: `pyyaml>=6` (used by the echemDB metadata parser); Web assets are shipped as package data.
- **Version alignment**: Python package and Bridge XPI both go to 0.3.0; contract guard updated.

### Notes
- The Bridge write endpoints were verified with the repository's fake-Zotero harness; real-Zotero 7/8 button-level verification is still recommended before relying on them for production imports.
- `v0.2.2` tag and Release stay as-is.

## [0.2.2] - 2026-12-14

### Fixed (tag/version mismatch)
- **`v0.2.1` 标签名不副实**：那个标签打在提交 `a98ebff` 上，而该提交的 `pyproject.toml`、`zotero-bridge/manifest.json`、`zotero-bridge/updates.json` 全都声明 `0.2.0`，CHANGELOG 也没有 `0.2.1` 条目——等于「标签说 0.2.1、内容说 0.2.0」。
- 本版把 Python 包与 Bridge XPI 一并升到 **`0.2.2`**（`pyproject.toml` / `__init__` 回退值 / `manifest.json` / `updates.json` / 合同测试同批对齐），CHANGELOG 补上本条目。
- **`v0.2.1` 标签与其 Release 保持原样，不改历史**；`0.2.1` 那次桥接修复（`update_link` 指向 `releases/latest/download`）已在 `main` 上，随本版 `v0.2.2` 一起发布。

## [0.2.0] - 2026-12-11

### Added (Zero-plugin PDF auto-recognition; Bridge XPI unchanged, remains 0.1.4)
- **`--recognize` for `import` / `run` / `fetch` (`--backend connector`)**: uploads each PDF via the Connector's `/connector/saveStandaloneAttachment` and waits on `/connector/getRecognizedItem`, letting Zotero's own "auto-recognize PDF" pipeline fill the bibliographic metadata. Recognized items are recorded with their item key when the Local API can find it.
- **No-duplicate failure policy**: when recognition returns `204`, the standalone PDF is kept as a top-level attachment and the row is reported as `needs_review`; the same PDF is never uploaded twice in one run. Only a definitive "endpoint missing" answer (`404/405/501`) falls back to the legacy `saveItems + saveAttachment` flow (nothing was stored); timeouts, connection resets and `5xx` mark the row `needs_review` without retrying, because the PDF may already be in the library.
- Scenario tests in `tests/test_importers.py` cover five cases — success, recognition-204, endpoint missing (404 and 501 → legacy fallback), lost response, and 5xx/202 (→ `needs_review`, no re-upload) — spanning three outcomes: created / needs_review / legacy fallback.

### Notes
- Recognition-mode items carry **no** `zotbatch:batch-*` tag (Zotero creates them), so `zotbatch rollback` does not apply; use `--backend bridge` when batch rollback matters.
- `--recognize` uses Zotero's built-in Connector service (`127.0.0.1:23119/connector/...`), the endpoint the official Zotero Connector uses — not the public Web API.

### Known issues
- Legacy fallback can leave an orphan parent item when `saveItems` succeeds but `saveAttachment` fails. The orphan carries the `zotbatch:batch-*` tag, so `zotbatch rollback <batch_id>` can remove it. Unchanged in this release (pre-existing behavior, not introduced by `--recognize`).

## [0.1.5] - 2026-12-10

### Added (M1 — No New Bridge Write Endpoints; Bridge XPI remains 0.1.4)
- **Read-only Zotero Local API inspection & resilience** (`zotbatch library collections/list/health` & MCP `zotbatch_library_query`, `zotbatch_library_health`): default 30s timeout (`--timeout` / `ZOTBATCH_ZOTERO_TIMEOUT`), `limit=50` pagination, 1x read-only GET retry with backoff, structured `ZoteroLocalAPIError` diagnostics (`url/start/pages_fetched/elapsed/timeout/attempts`), and progressive annotation fetch (`library health` skips PDF annotations; `kb sync` fetches annotations on demand per PDF attachment).
- **Multi-source academic search & legal OA fetch** (`zotbatch search`, `zotbatch fetch` & MCP `zotbatch_search`, `zotbatch_fetch`): aggregates OpenAlex, CrossRef, and arXiv; enforces strict exact-ID deduplication (title-similar items flagged `possible_duplicate`, never merged); runs legal OA PDF waterfall (`arXiv -> PMC -> OpenAlex OA -> Unpaywall`) with opt-in allowlisted `ZOTBATCH_PDF_HOOK` (disabled by default, no `shell=True`); tags paywalled no-PDF items `zotbatch:needs-pdf` (Option A; metadata-only writes supported via `connector` / `bibtex`, while `bridge` marks `deferred_no_pdf` until M2).
- **Read-only Declarative Taxonomy Diff** (`zotbatch organize plan` & MCP `zotbatch_organize_plan`): validates additive-only vs `--allow-move` proposals against a Zotero snapshot without mutating Zotero (`apply`/`undo` deferred to M2).
- **Obsidian-compatible Markdown Knowledge Base & FTS5 trigram index** (`zotbatch kb sync/overview/query/read/validate` & MCP tools): field-level SoT preserving user/Agent reading notes and custom non-`zot_*` YAML byte-for-byte; immutable `papers/<ZOTERO_ITEM_KEY>.md` filenames with YAML `aliases` history; scoped broken-link audit (errors in MOC/managed blocks only, hints in user notes); isolated `state_dir` (default `<vault>/../.zotbatch-kb`); hard-failing SQLite FTS5 `trigram` tokenizer with automatic parameterized `LIKE` fallback for `<3`-character CJK queries.
- `ZoteroWriteBackend` protocol abstraction in `zotbatch.importers.base` preparing for future M3 Web API support.
- Split `skill/zotbatch/SKILL.md` (kept under 6,144 B) + `skill/zotbatch/references/m1-commands.md`.

### Fixed
- Unified Python package version discovery (`zotbatch.__version__` reads from `importlib.metadata.version("zotbatch")`), resolving prior `0.1.1`/`0.1.4` drift.

## [0.1.2] - [0.1.4] - 2026-12-09 / 2026-12-10

### Fixed
- `0.1.2`: Updated `zotero-bridge/manifest.json` `strict_max_version` to `"10.*"` after Zotero 10.0.10 rejected `"*"` during author real-machine installation; normalized CRLF->LF in deterministic `.xpi` builds.
- `0.1.3`: Added `applications.zotero.update_url` and `zotero-bridge/updates.json` required by Zotero 10 manifest validation.
- `0.1.4`: Pointed `update_url` to GitHub Releases `releases/latest/download/updates.json` and uploaded `updates.json` in `release.yml`.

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
