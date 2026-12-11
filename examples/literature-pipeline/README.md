# Literature Pipeline: DOI list → OA PDF → Zotero

`download-and-import.mjs` is a self-contained script (also usable outside the `zotbatch` CLI) that turns a
Markdown DOI list into items in your local Zotero library, using legal open-access sources only.

## What it does

1. Reads a Markdown table and extracts the DOIs (one paper per row).
2. Deduplicates against your existing Zotero library through the local API (`127.0.0.1:23119/api/`).
3. Resolves a legal OA PDF through a waterfall: **OpenAlex → Unpaywall → Europe PMC**, preferring
   repository `publishedVersion` over `acceptedVersion`/`submittedVersion`, and validates that the
   downloaded bytes really start with `%PDF-`.
4. Imports the PDF through the Zotero Connector endpoints `saveStandaloneAttachment` +
   `getRecognizedItem`, letting Zotero's own "recognize PDF" step fill in the bibliographic metadata.
5. Writes a status table (and a JSON summary) for the whole run.

## Prerequisites

- Zotero desktop running, with its local HTTP server reachable at `127.0.0.1:23119`.
- Node.js 18+ (`node --version`).
- `curl` available on the system (`curl.exe` on Windows).

## Usage

```bash
node examples/literature-pipeline/download-and-import.mjs --清单 <清单.md> [--出 <目录>] [--只下 N]
```

- `--清单` — path to the Markdown list (required).
- `--出` — output directory for the downloaded PDFs and the status table (default `agy-文献端`).
- `--只下` — stop after N successful downloads; the remaining rows are reported as skipped.

Optional: `--库 <base URL>` (default `http://127.0.0.1:23119`) and `--邮箱 <mailto>` (contact address
sent in the `User-Agent` to OpenAlex/Unpaywall).

## List format

A Markdown table with a `DOI` column; each row is one paper:

```markdown
| Title | Year | DOI |
| :--- | :--- | :--- |
| Some paper | 2024 | 10.1234/abcd.5678 |
```

Tables without a DOI column are ignored, and DOIs are de-duplicated case-insensitively.

## Status values

| Status | Meaning |
| :--- | :--- |
| `已存在` (already in library) | The DOI (or a matching standalone attachment) is already in Zotero. |
| `无 OA` (no OA copy) | No legal open-access PDF was found in any waterfall source. |
| `下载失败` (download failed) | A candidate URL was found but the PDF could not be fetched or failed `%PDF-` validation. |
| `识别失败(204)` (recognition failed) | The PDF was uploaded, but `getRecognizedItem` returned `204`, so Zotero could not build the parent item. |
| `成功` (success) | PDF uploaded and the parent item recognized. |
| `跳过(达上限)` (skipped, limit reached) | Not processed because `--只下 N` had already been reached. |

## Boundaries

- Does not bypass WAFs, paywalls, or anti-bot challenges; only open-access sources are used.
- Stops retrying a URL on `202 / 401 / 403 / 404 / 410` and reports it instead of hammering the site.
- Never imports the same paper twice: the library is checked both before the upload and after it.
