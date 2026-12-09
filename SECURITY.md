# Security Policy

## Supported versions

`zotbatch` is pre-1.0; security fixes land on the latest release only.

| Component | Versions |
| :--- | :--- |
| `zotbatch` CLI / MCP server / Python API | 0.1.x |
| `zotbatch-bridge.xpi` Zotero plugin | 0.1.x |

## Reporting a vulnerability

Please use GitHub's private reporting flow: **Security → Report a vulnerability** on
<https://github.com/hhxx1999/zotbatch>. Do not open a public issue for anything that could
let another user's import corrupt a library.

Acknowledged within 7 days; a fix or a documented mitigation within 30 days.

## Threat model

The Bridge plugin runs **inside the Zotero process** and can mutate the user's library, so
the trust boundary is deliberately narrow and documented:

1. **Loopback only.** The HTTP server binds `127.0.0.1` via `nsIServerSocket.init(port, true, -1)`.
   It is not reachable from the LAN.
2. **Bearer token on every mutating route.** A 256-bit token is generated per session and
   written to `~/.zotbatch/bridge-token.json` with mode `0600` on POSIX. `GET /health` is the
   only unauthenticated route and reveals plugin version, Zotero version and port only.
3. **No direct database access.** `zotero.sqlite` is never opened or written. All mutations go
   through `Zotero.*` APIs, so Zotero's own sync, undo and full-text indexing stay intact.
4. **Reversible mutations.** Rollback moves items to the Zotero Trash through
   `Zotero.Items.trashTx`; nothing is permanently erased.
5. **Bounded input.** Request bodies are capped at 2 MB; larger requests get `413` and are dropped.
6. **Idempotent mutations.** `POST /v1/items/import` persists `idempotencyKey -> itemKey` in
   `~/.zotbatch/bridge-idempotency.json` (capped at the 5 000 most recent keys), so a replayed
   request returns the original item instead of creating a duplicate.
7. **No half-imported records.** If attachment creation fails after the parent item was saved,
   the Bridge trashes that item and answers `rolledBack: true`.

### Known limitations

- Any local process running as the same OS user can read `bridge-token.json` and act on that
  user's behalf. The token defends against remote or cross-origin callers, not a compromised
  local account.
- The plugin does not answer CORS preflights: browser pages cannot reach the mutating routes
  because the `Authorization` header forces a preflight the plugin never satisfies.

## Dependency surface

Runtime dependency: `pypdf` (BSD-3-Clause). `pymupdf` is an optional extra. The plugin ships no
third-party JavaScript.
