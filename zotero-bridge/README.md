# ZotBatch Bridge (Zotero 7/8+ Companion Plugin)

A minimal, auditable, zero-build-dependency Zotero 7/8+ plugin that exposes three localhost-only endpoints so `zotbatch` CLI and MCP agents can:

- Create nested Zotero collections mirroring your folder tree
- Import PDFs as **Stored** (`importFromFile`) **or Linked** (`linkFromFile`) attachments
- Safely roll back an entire import batch by moving items tagged `zotbatch:batch-<id>` to Zotero Trash

## Security Model

1. **Loopback-only binding**: Uses Mozilla's `nsIServerSocket.init(23120, true, -1)` — never listens on LAN/0.0.0.0.
2. **Per-session 256-bit Bearer Token**: Generated at Zotero startup and written to `~/.zotbatch/bridge-token.json` (`0600` on macOS/Linux). All write endpoints require `Authorization: Bearer <token>`.
3. **No direct SQLite writes**: Uses official `Zotero.Item`, `Zotero.Collection`, `Zotero.Attachments`, and `Zotero.Items.trashTx` APIs only.

## Build & Install

```bash
python scripts/build_xpi.py
```

Then in Zotero 7/8+:

1. Open **Tools → Plugins** (工具 → 插件)
2. Click the gear icon → **Install Plugin From File...**
3. Select `dist/zotbatch-bridge.xpi`
4. Verify with `zotbatch status`
