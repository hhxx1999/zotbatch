# zotbatch

[![CI](https://github.com/hhxx1999/zotbatch/actions/workflows/ci.yml/badge.svg)](https://github.com/hhxx1999/zotbatch/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/hhxx1999/zotbatch)](https://github.com/hhxx1999/zotbatch/releases)
[![License](https://img.shields.io/badge/license-MIT%20%2B%20AGPL--3.0-blue)](./LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12%20%7C%203.13-blue)](./pyproject.toml)
[![Zotero](https://img.shields.io/badge/Zotero-7%20%2F%208%2B-orange)](https://www.zotero.org/)

**Agent-first batch PDF importer for Zotero 7/8+.**  
Deterministic pipeline (`scan → resolve → plan → import → report`) for English, Chinese, arXiv, no-DOI, and scanned literature PDFs — with nested collection mapping, **Stored & Linked** attachment modes, deduplication, checkpoint resume, safe rollback, CLI JSON contracts, and built-in **MCP + Agent Skill**.

[中文文档 (README_ZH.md)](./README_ZH.md) · [Architecture](./docs/architecture.md) · [Agent & MCP Guide](./docs/agent-integration.md) · [Bridge Plugin](./zotero-bridge/README.md)

---

## Why `zotbatch`?

Dragging 300 PDFs directly into Zotero fails silently on Chinese papers, dissertations, industry reports, and scanned PDFs — and gives scripts or AI agents no dry-run preview, no deduplication audit, and no way to roll back mistakes.

`zotbatch` fixes this with a **two-layer hybrid architecture** (and **never touches `zotero.sqlite` directly**):

```mermaid
flowchart LR
    A[Local PDF Tree] --> B[zotbatch scan\nSHA-256 + Text + IDs]
    B --> C[zotbatch resolve\nCrossRef / OpenAlex / arXiv\nPubMed / ZH Heuristics / Opt-in LLM]
    C --> D[zotbatch plan\nDry-Run + Zotero Local API Dedup]
    D --> E{Import Backend}
    E -->|Full Power| F[ZotBatch Bridge .xpi\nNested Collections + Stored/Linked + Rollback]
    E -->|Zero-Plugin| G[Zotero Connector\n127.0.0.1:23119 Stored]
    E -->|Portable| H[BibTeX + Manifest\nFile -> Import]
    F & G & H --> I[JSON / Markdown / CSV Report\n+ Checkpoint Resume]
```

## Key Features

- **Multi-source metadata waterfall**: CrossRef (DOI) → OpenAlex (DOI + fuzzy EN/ZH title) → arXiv → PubMed → Chinese/English first-page & filename heuristics → opt-in OpenAI-compatible LLM & external OCR command hook.
- **Dry-run & deduplication gate**: Checks both in-batch duplicates (SHA-256, DOI, normalized title+year) and existing Zotero 7/8 library items via Zotero's read-only Local API (`127.0.0.1:23119/api/`).
- **Stored & Linked attachments + Nested Collections**: Preserves your folder tree as nested Zotero collections and supports both Zotero-managed copies (`--mode stored`) and WebDAV/cloud-folder linked files (`--mode linked`).
- **3 pluggable backends**: Start zero-plugin (`connector` or `bibtex`), or install the ~430-line auditable (AGPL-3.0-or-later) `zotbatch-bridge.xpi` for full nested collections, Linked files, and one-command batch rollback.
- **Idempotent & resumable**: JSONL checkpointing (`--resume`), a per-item idempotency key (`<batchTag>:<sha256>`) that makes a retried import return the original item instead of creating a duplicate, deterministic exit codes (`0` success, `2` review/partial, `1` fatal), and `zotbatch:batch-<id>` tagging for safe rollback to Zotero Trash.
- **AI Agent native**: Every command supports `--json`, plus a zero-dependency stdio MCP server (`zotbatch mcp`) and a ready-to-install [`SKILL.md`](./skill/zotbatch/SKILL.md) for Claude Code, Cursor, WorkBuddy, and Antigravity.

---

## Backend Comparison

| Capability | `bridge` (`zotbatch-bridge.xpi`) | `connector` (Zero-Plugin) | `bibtex` (Zero-Plugin) |
| :--- | :---: | :---: | :---: |
| Zotero 7/8+ support | Yes | Yes | Yes |
| `stored` attachments | Yes | Yes | Yes (via Zotero Import) |
| `linked` attachments (WebDAV / OneDrive / Jianguoyun) | **Yes** | No | Yes (portable manifest) |
| Auto-create nested collections from folders | **Yes** | Active collection only | Tagged via keywords |
| One-command batch rollback to Trash | **Yes** | Manual via batch tag | N/A |
| Requires Zotero running | Yes | Yes | No (offline) |

> Looking for a DOI-list → OA PDF → Zotero pipeline? See [`examples/literature-pipeline`](./examples/literature-pipeline).

---

## Quickstart

### 1. Install CLI

```bash
pip install -e .
# Optional faster PDF parser (PyMuPDF):
pip install -e ".[fast]"
```

> **Not yet on PyPI.** Install from source: `pip install git+https://github.com/hhxx1999/zotbatch@main`

### 2. (Optional) Build & Install the Zotero 7/8 Bridge Plugin

```bash
python scripts/build_xpi.py
```

In Zotero 7/8+: **Tools → Plugins → Gear icon → Install Plugin From File...** → select `dist/zotbatch-bridge.xpi`.

Check connectivity:

```bash
zotbatch status --json
```

### 3. Dry-Run First (Safe Default)

`zotbatch run` defaults to **dry-run** and writes a reviewable plan + Markdown/JSON report under `.zotbatch/`:

```bash
zotbatch run ./papers \
  --mode stored \
  --root-collection "Literature/2026"
```

### Watch a local PDF folder

`zotbatch watch` polls a folder recursively. It records each new PDF as `queued`
in an append-only JSONL state file (default: `<folder>/.zotbatch-watch.jsonl`).
The record contains absolute `path`, `sha256`, byte `size`, `mtime`, and
`status` (`queued`, `processed`, or `skipped`). A second path with identical
SHA-256 is recorded as `skipped`; polling the same path and content again adds
no row. Changed content at the same path is queued as new content.

```bash
zotbatch watch --dir ./papers --once
zotbatch watch --dir ./papers --interval 5 --state ./watch-state.jsonl
zotbatch watch --dir ./papers --once --execute
```

Without `--execute`, watch only hashes local PDFs and queues them; it makes no
network calls or PDF downloads. With `--execute`, each queued PDF is passed to
the existing `run` pipeline with `--offline --no-zotero-check --execute`. The
default bridge backend may contact a locally running Zotero Bridge to import.
A PDF becomes `processed` only when `run` returns success; failures stay queued
for a later poll. Run artifacts use a system temporary directory and are
removed after each attempt. `--once` makes one poll and exits.
### 4. Execute Batch Import

```bash
# Full power with nested collections + Stored or Linked mode:
zotbatch run ./papers \
  --execute \
  --backend bridge \
  --mode linked \
  --root-collection "Literature/2026" \
  --resume \
  --json
```

Or zero-plugin fallback:

```bash
zotbatch run ./papers --execute --backend connector --mode stored
# Or offline portable BibTeX bundle:
zotbatch run ./papers --execute --backend bibtex --offline
```

### 4b. Let Zotero Recognize PDFs (`--backend connector --recognize`)

`--recognize` uploads each PDF as a **standalone attachment** and lets Zotero's own
"auto-recognize PDF" pipeline fill in the bibliographic metadata (title, authors, DOI,
journal) — no separate metadata lookup needed for recognizable PDFs:

```bash
zotbatch run ./papers --execute --backend connector --recognize --mode stored
```

How it behaves:

- Zotero creates the parent item; the report records its item key when the Local API can find it.
- If Zotero cannot recognize a PDF (Connector API returns `204`), the PDF stays as a top-level
  attachment and the row is reported as `needs_review`. The same PDF is **never uploaded twice**,
  so a failed recognition cannot create a duplicate item.
- If the upload times out or returns `5xx`, the outcome is unknown: the row becomes `needs_review`
  and the PDF is **not** retried (it may already be in the library). Only a definitive
  `404/405/501` (endpoint missing, nothing stored) falls back to `saveItems + saveAttachment`.
- Items created this way carry **no** `zotbatch:batch-*` tag (Zotero creates them), so
  `zotbatch rollback` cannot remove them. Use `--backend bridge` when batch rollback matters.
- A recognition-failed row leaves a top-level PDF in the library. Clean it up before re-running,
  otherwise a rerun uploads a second copy.
- This uses Zotero's built-in Connector service (`127.0.0.1:23119/connector/...`), not the public
  Web API. It is the same endpoint the official Zotero Connector uses; if a future Zotero version
  removes it, `--recognize` falls back to the normal `saveItems + saveAttachment` path.

### 5. Roll Back a Batch (Bridge Backend)

```bash
zotbatch rollback <batch_id> --dry-run
zotbatch rollback <batch_id>
```

---

## CNKI / Wanfang local bibliography exports

Parse bibliography files you exported yourself. The command reads only local `.ris` or `.txt` files and writes candidate metadata to JSON; it does not contact CNKI, Wanfang, Zotero, or any PDF service, and it does not import items into Zotero.

```bash
zotbatch cn import --source cnki --file ./references.ris --out ./cn-candidates.json
zotbatch cn import --source wanfang --file ./references.txt --out ./wanfang-candidates.json
```

RIS supports `TY/TI/AU/PY/JO/DO/AB/ER` (including repeated `AU` lines); it also keeps `VL/IS/SP/EP` when present. Text parsing supports numbered journal references such as `[1] 张三, 李四. 标题[J]. 期刊, 2024, 12(3): 45-56.` and an optional DOI. Other citation styles are skipped; an empty or unsupported export fails with exit code 1 and writes no output.

The output has `candidates`, `source`, and `needs_pdf: true`. Each candidate has `oa_status: "closed_or_unknown"`, `metadata.source` set to `cnki` or `wanfang`, and the `zotbatch:needs-pdf` tag. This status does not claim a PDF is unavailable; it records that the local export supplies no verified PDF.

---

## Step-by-Step Pipeline (For Scripts & Agents)

```bash
zotbatch scan ./papers --root-collection "NLP" -o scan.json --json
zotbatch resolve scan.json -o resolved.json --json
zotbatch plan resolved.json --mode stored -o plan.json --markdown plan.md --json
zotbatch import plan.json --backend bridge --checkpoint run.jsonl --resume -o report.json --json
zotbatch report report.json --format csv -o report.csv
```

---

## Local plan review page

After `zotbatch plan` writes `plan.json`, inspect and revise its collection paths and skip choices locally:

```bash
zotbatch web --plan plan.json --host 127.0.0.1 --port 0
```

Open the printed URL, review the table, and select **Export**. This writes `plan.reviewed.json` beside the source plan. The source `plan.json` is unchanged. An existing reviewed file is never overwritten; exporting again returns HTTP 409. The page runs only on `127.0.0.1` and does not import anything into Zotero.

```bash
zotbatch import plan.reviewed.json --backend bridge --dry-run
# After checking the dry-run report, run the same command without --dry-run to import.
```

The page keeps duplicate decisions in the source plan. It can mark additional rows as skipped but cannot turn a duplicate or failed row into a new import.

---
## Opt-in LLM & OCR Fallbacks (No-DOI / Chinese / Scanned PDFs)

Copy `.env.example` and configure only what you need (zero secrets are ever hardcoded):

```bash
export ZOTBATCH_LLM_BASE_URL="https://api.openai.com/v1"
export ZOTBATCH_LLM_API_KEY="sk-..."
export ZOTBATCH_LLM_MODEL="gpt-4o-mini"

# Optional external OCR command for scanned PDFs ({pdf} is replaced safely without shell=True)
export ZOTBATCH_OCR_CMD="tesseract {pdf} stdout -l chi_sim+eng"

zotbatch run ./chinese-and-scanned-papers --llm --json
```

---

## echemDB CSV + YAML to LSV diagnosis inputs

Install the CLI with its declared dependencies, then convert one echemDB source entry:

~~~bash
zotbatch echemdb convert --yaml entry.yaml --csv entry.csv --out ./diagnose-input
~~~

This creates `A.csv`, `meta.json` and `manifest.json`. For two entries:

~~~bash
zotbatch echemdb pair --a-yaml a.yaml --a-csv a.csv --b-yaml b.yaml --b-csv b.csv --out ./diagnose-pair
~~~

The pair command also creates `B.csv`. Both commands refuse to replace existing output files. The manifest records the source citation, echemDB schema version, UTC generation time, CC-BY-4.0 license and SHA-256 hashes of each input. The converter reads column names and units from YAML, preferring the mapped current density `j`; it divides mapped current `I` by the recorded geometric area only when `j` is absent.

Unknown experimental conditions remain `null` in `meta.json`. The LSV diagnoser can read the generated files, but may block a comparison until required conditions such as scan direction, cycle index and IR correction are supplied from evidence.

---
## MCP & AI Agent Integration

Add to your MCP client config (Claude Desktop, Cursor, WorkBuddy, Antigravity, etc.):

```json
{
  "mcpServers": {
    "zotbatch": {
      "command": "zotbatch",
      "args": ["mcp"]
    }
  }
}
```

Or install the bundled Agent Skill from [`skill/zotbatch/SKILL.md`](./skill/zotbatch/SKILL.md). See [`docs/agent-integration.md`](./docs/agent-integration.md) for full tool schemas and examples.

---

## Security & Safety

- **No direct SQLite writes**: Never mutates `zotero.sqlite` directly.
- **Loopback-only Bridge**: `zotbatch-bridge.xpi` binds strictly to `127.0.0.1:23120` and requires a random 256-bit per-session Bearer token (pass via `ZOTBATCH_BRIDGE_TOKEN` env var or `~/.zotbatch/bridge-token.json`). To uninstall/disable the Bridge plugin at any time: Zotero **Tools → Plugins → ZotBatch Bridge → Disable / Remove** and delete `~/.zotbatch/bridge-token.json`.
- **Reversible Rollback**: Rollback moves items to **Zotero Trash** (`Zotero.Items.trashTx`), never permanently deleting user data.
- **Atomic per item**: if linking or copying the PDF fails after the parent item was saved, the Bridge trashes that item and answers `rolledBack: true` — no half-imported records are left behind.
- **Honest deduplication**: the plan records how many library items were compared (`zotero_indexed_items`) and sets `zotero_index_truncated` when a cap was reached, so a partial duplicate check is never reported as a complete one.
- **Isolated state directories**: `~/.zotbatch/` (global Bridge runtime), `Path.cwd()/.zotbatch` (per-batch plans/reports), and `<vault>/../.zotbatch-kb` (configurable per-vault KB `state_dir`, strictly outside the Obsidian vault root).
- **Opt-in PDF Hook allowlist**: `ZOTBATCH_PDF_HOOK` is disabled by default and requires both `--allow-pdf-hook` and `ZOTBATCH_PDF_HOOK_ALLOWLIST` (never `shell=True`).
- **Zotero compatibility & scope**: Compatible with Zotero 7.0+ (Bridge XPI `0.3.0`, `strict_max_version: "10.*"`; install on Zotero 10.0.10 was tested by the author per commit `d0412b0`). Local agents (`127.0.0.1`) are supported today; cloud agents via Zotero Web API are planned for M3.

## Capabilities (v0.3.0)

- **Read-only Zotero inspection & taxonomy health**: `zotbatch library collections|list|health --json`
- **Multi-source search & legal OA fetch**: `zotbatch search "<query>"` & `zotbatch fetch <DOI|arXiv|title>` (strict exact-ID dedup; title-similar flagged `possible_duplicate`, never merged; paywalled items tagged `zotbatch:needs-pdf`)
- **Organize planning & write-back**: `zotbatch organize plan proposals.json` (default additive-only; `--allow-move` required to preview removals) plus the Bridge write endpoints `POST /v1/items/create`, `POST /v1/organize/apply`, `POST /v1/organize/undo` (Bearer token; `apply` refuses removals unless `allowMove: true`; `undo` restores the recorded snapshot and reports conflicts; mutations go through the official Zotero JS API, never direct `zotero.sqlite` writes). A `Needs PDF` collection is maintained for `needsPdf` items.
- **Obsidian-compatible Knowledge Base & Chinese FTS5 search**: `zotbatch kb sync|overview|query|read|validate` (immutable `papers/<ZOTERO_ITEM_KEY>.md` filenames, YAML `aliases` history, lossless user reading notes, hard-failing FTS5 `trigram` + `<3`-char CJK `LIKE` fallback)
- **Local Web review page**: `zotbatch web --plan plan.json --host 127.0.0.1 --port 0` (stdlib-only table to adjust collection paths / skip rows and export `plan.reviewed.json`; source plan untouched)
- **Watch-folder polling**: `zotbatch watch --dir ./papers --once` (or `--interval N`) — hashes local PDFs, records queued rows in an append-only JSONL state file, dedups identical content, ignores non-PDF; `--execute` feeds queued PDFs into the `run` pipeline
- **CNKI / Wanfang local bibliography import**: `zotbatch cn import --source cnki|wanfang --file references.ris --out candidates.json` (parses locally exported `.ris` / numbered `[J]` text; `needs_pdf: true`; never contacts CNKI/Wanfang)
- **echemDB connector**: `zotbatch echemdb convert|pair` (echemDB CSV+YAML → `A.csv` / `meta.json` / `manifest.json`, plus `B.csv` for pairs; for `electrochem-verify` LSV diagnosis)

## Roadmap

- **v0.3.0 (Current / M2)**: Bridge write endpoints (`items/create`, `organize/apply`, conflict-aware `organize/undo`), `Needs PDF` collection support, local Web review page, watch-folder polling, CNKI/Wanfang local bibliography import, echemDB CSV+YAML connector; Python package and Bridge XPI both `0.3.0`.
- **M1 (v0.1.5)**: Batch PDF pipeline + read-only Zotero inspection/health + multi-source OA search/fetch + read-only organize diff + Obsidian KB vault & FTS5 trigram index + 15 stdio MCP tools + `SKILL.md` (Bridge XPI stayed `0.1.4` through M1).
- **Next / M3**: Zotero Web API write backend for cloud agents; watch-folder daemon mode (the current watcher is polling-only).

## License

This project is **dual-licensed**:

- **Python side** (`src/`, `scripts/`, `tests/`, `skill/`): [MIT](./LICENSE)
- **Zotero plugin side** (`zotero-bridge/`, i.e. everything inside the `.xpi`): [AGPL-3.0-or-later](./zotero-bridge/LICENSE)
  The plugin runs inside the Zotero process and calls `Zotero.*` / XPCOM directly; publishing it under the same copyleft terms as Zotero is the safer reading. Its source is the `zotero-bridge/` directory.

### Trademark & non-affiliation

ZotBatch is an independent open-source project, **not affiliated with or endorsed by the Zotero project or the Corporation for Digital Scholarship**. Zotero is a trademark of the Corporation for Digital Scholarship.

Third-party dependency: `pypdf` (BSD-3-Clause), installed at runtime; its source is not bundled in this repository.
