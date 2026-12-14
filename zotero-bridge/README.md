# ZotBatch Bridge (Zotero 7/8+ Companion Plugin)

A minimal, auditable, zero-build-dependency Zotero 7/8+ plugin that exposes six localhost-only endpoints so `zotbatch` CLI and MCP agents can:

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

## Write endpoints

All POST endpoints require the Bearer token in `~/.zotbatch/bridge-token.json`. Requests and responses use JSON. The bridge writes through Zotero's JavaScript API in the user library.

| Endpoint | Request body | Result |
| --- | --- | --- |
| `POST /v1/items/create` | `{"item":{"itemType":"journalArticle","title":"Example","tags":["review"]},"collectionPath":["Project","Reading"],"batchTag":"zotbatch:batch-123","idempotencyKey":"unique-123","needsPdf":true}` | `{ok, duplicate, itemKey, collectionKey, needsPdfCollectionKey}` |
| `POST /v1/organize/apply` | `{"allowMove":false,"operations":[{"itemKey":"ITEMKEY","addCollections":[["Project","Reading"]],"removeCollections":[]}]}` | `{ok, applied:[{itemKey,added,removed}], snapshotId}` |
| `POST /v1/organize/undo` | `{"snapshotId":"...","force":false}` | `{ok, restored, conflicts}` |

`items/create` creates a metadata-only item, without importing a PDF. With `needsPdf:true`, it ensures a root `Needs PDF` collection, adds the item there, and applies the `zotbatch:needs-pdf` tag. Replaying the same `idempotencyKey` returns the original item; this key is distinct from the PDF import endpoint's keys.

`organize/apply` adds memberships by default. A nonempty `removeCollections` requires `allowMove:true`; otherwise the entire request returns HTTP 400 without changing items. Paths are arrays of collection names from the user library root. `added` and `removed` contain collection keys. The snapshot records before and after collection keys for each item.

`organize/undo` restores each item's prior memberships. If current memberships differ from the recorded after state, the item is listed in `conflicts` and left untouched. `force:true` overrides that check. An unknown snapshot ID returns HTTP 404. Snapshots live only in plugin memory and are lost when the plugin or Zotero restarts; created collections themselves are not removed by undo.
