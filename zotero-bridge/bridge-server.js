/* global Components, Services, Zotero, IOUtils, PathUtils, crypto, TextEncoder, TextDecoder */
"use strict";

/**
 * ZotBatch Bridge — localhost-only HTTP bridge for Zotero 7/8+.
 *
 * Security guarantees:
 * 1. Binds strictly to loopback (127.0.0.1) via nsIServerSocket(port, true, -1).
 * 2. Requires a random 256-bit Bearer token on all mutating endpoints.
 * 3. Persists token to ~/.zotbatch/bridge-token.json (user-only permissions on POSIX).
 * 4. Never writes directly to zotero.sqlite; uses official Zotero JS APIs only.
 */
var ZotBatchBridge = (function () {
  const DEFAULT_PORT = 23120;
  let pluginVersion = "unknown";
  const MAX_BODY_BYTES = 2 * 1024 * 1024; // 2 MB metadata JSON cap
  const IDEMPOTENCY_MAX_ENTRIES = 5000;

  let serverSocket = null;
  let authToken = null;
  let activePort = DEFAULT_PORT;
  // key -> { itemKey, attachmentKey, collectionKey, createdAt }
  const idempotency = new Map();
  const MAX_SNAPSHOTS = 500;
  const snapshots = new Map();
  const BIBLIOGRAPHIC_TYPES = new Set([
    "artwork", "audioRecording", "bill", "blogPost", "book", "bookSection", "case",
    "computerProgram", "conferencePaper", "dataset", "dictionaryEntry", "document",
    "email", "encyclopediaArticle", "film", "forumPost", "hearing", "instantMessage",
    "interview", "journalArticle", "letter", "magazineArticle", "manuscript", "map",
    "newspaperArticle", "patent", "podcast", "preprint", "presentation", "radioBroadcast",
    "report", "standard", "statute", "thesis", "tvBroadcast", "videoRecording", "webpage",
  ]);

  let writeQueue = Promise.resolve();

  function enqueueWrite(work) {
    const result = writeQueue.then(work);
    // A rejected request must not block later writers.
    writeQueue = result.catch(() => {});
    return result;
  }

  function generateToken() {
    const bytes = new Uint8Array(32);
    if (typeof crypto !== "undefined" && crypto.getRandomValues) {
      crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i++) {
        bytes[i] = Math.floor(Math.random() * 256);
      }
    }
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function persistTokenFile(port, token) {
    try {
      const homeDir = Services.dirsvc.get("Home", Components.interfaces.nsIFile).path;
      const cfgDir = PathUtils.join(homeDir, ".zotbatch");
      await IOUtils.makeDirectory(cfgDir, { ignoreExisting: true });
      const tokenPath = PathUtils.join(cfgDir, "bridge-token.json");
      const payload = JSON.stringify(
        {
          port,
          token,
          version: pluginVersion,
          updatedAt: new Date().toISOString(),
        },
        null,
        2
      );
      await IOUtils.writeUTF8(tokenPath, payload + "\n");
      try {
        await IOUtils.setPermissions(tokenPath, 0o600);
      } catch (_permErr) {
        // Windows ignores POSIX mode bits; safe to continue.
      }
    } catch (err) {
      Zotero.logError("ZotBatchBridge failed to write bridge-token.json: " + err);
    }
  }

  function constantTimeEqual(a, b) {
    if (!a || !b || a.length !== b.length) return false;
    let diff = 0;
    for (let i = 0; i < a.length; i++) {
      diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
    }
    return diff === 0;
  }

  function verifyAuth(headers) {
    const raw = headers["authorization"] || "";
    const prefix = "Bearer ";
    if (!raw.startsWith(prefix)) return false;
    const supplied = raw.slice(prefix.length).trim();
    return constantTimeEqual(supplied, authToken);
  }

  function idempotencyFilePath() {
    try {
      const homeDir = Services.dirsvc.get("Home", Components.interfaces.nsIFile).path;
      return PathUtils.join(homeDir, ".zotbatch", "bridge-idempotency.json");
    } catch (_err) {
      return null;
    }
  }

  async function loadIdempotency() {
    const filePath = idempotencyFilePath();
    if (!filePath) return;
    try {
      if (!(await IOUtils.exists(filePath))) return;
      const parsed = JSON.parse(await IOUtils.readUTF8(filePath));
      for (const [key, value] of Object.entries(parsed || {})) {
        if (key && value && typeof value === "object") idempotency.set(key, value);
      }
    } catch (err) {
      Zotero.logError("ZotBatchBridge: ignoring unreadable idempotency file: " + err);
    }
  }

  async function persistIdempotency() {
    const filePath = idempotencyFilePath();
    if (!filePath) return;
    try {
      const dir = PathUtils.parent(filePath);
      await IOUtils.makeDirectory(dir, { ignoreExisting: true });
      const entries = Array.from(idempotency.entries()).slice(-IDEMPOTENCY_MAX_ENTRIES);
      const payload = JSON.stringify(Object.fromEntries(entries), null, 2);
      const tmpPath = filePath + ".tmp";
      await IOUtils.writeUTF8(tmpPath, payload + "\n");
      await IOUtils.move(tmpPath, filePath);
    } catch (err) {
      Zotero.logError("ZotBatchBridge: could not persist idempotency map: " + err);
    }
  }

  function rememberIdempotency(key, record) {
    if (!key) return;
    idempotency.set(key, record);
    while (idempotency.size > IDEMPOTENCY_MAX_ENTRIES) {
      const oldest = idempotency.keys().next().value;
      idempotency.delete(oldest);
    }
    persistIdempotency();
  }

  function replayRecord(key) {
    const record = idempotency.get(key);
    if (!record) return null;
    try {
      const libraryID = Zotero.Libraries.userLibraryID;
      if (Zotero.Items.getByLibraryAndKey(libraryID, record.itemKey)) return record;
      idempotency.delete(key); // the user deleted the item: allow a genuinely fresh import
    } catch (_err) {
      return record;
    }
    return null;
  }

  function saveObject(object, inTransaction) {
    return inTransaction ? object.save() : object.saveTx();
  }

  async function resolveCollectionPath(collectionPath, create, inTransaction = false) {
    if (!Array.isArray(collectionPath) || collectionPath.length === 0) {
      return null;
    }
    const libraryID = Zotero.Libraries.userLibraryID;
    let parentID = null;
    let current = null;

    for (const rawName of collectionPath) {
      const name = String(rawName || "").trim();
      if (!name) continue;

      const siblings = parentID
        ? Zotero.Collections.getByParent(parentID)
        : Zotero.Collections.getByLibrary(libraryID);

      let found = siblings.find((c) => c.name === name);
      if (!found) {
        if (!create) return null;
        found = new Zotero.Collection();
        found.libraryID = libraryID;
        found.name = name;
        if (parentID) {
          found.parentID = parentID;
        }
        await saveObject(found, inTransaction);
      }
      current = found;
      parentID = found.id;
    }
    return current;
  }

  function ensureCollectionPath(path, inTransaction = false) {
    return resolveCollectionPath(path, true, inTransaction);
  }

  function findCollectionPath(path) {
    return resolveCollectionPath(path, false);
  }

  async function ensureNeedsPdfCollection() {
    return ensureCollectionPath(["Needs PDF"]);
  }

  function collectionKeys(item) {
    return item.getCollections().map((id) => Zotero.Collections.get(id))
      .filter(Boolean).map((collection) => collection.key).sort();
  }

  function validPath(path) {
    return Array.isArray(path) && path.length > 0 &&
      path.every((name) => typeof name === "string" && name.trim());
  }

  async function handleCreateItem(body) {
    if (!body.item || typeof body.item !== "object" || Array.isArray(body.item) ||
        (body.collectionPath !== undefined && !validPath(body.collectionPath))) {
      return { status: 400, json: { error: "item and a valid collectionPath are required" } };
    }
    const data = body.item;
    const itemType = data.itemType === undefined ? "journalArticle" : data.itemType;
    if (!BIBLIOGRAPHIC_TYPES.has(itemType)) {
      return { status: 400, json: { error: "Invalid bibliographic itemType" } };
    }
    if (body.batchTag !== undefined &&
        (typeof body.batchTag !== "string" || !body.batchTag.startsWith("zotbatch:batch-"))) {
      return { status: 400, json: { error: "batchTag must start with 'zotbatch:batch-'" } };
    }
    const key = String(body.idempotencyKey || "").trim();
    const replayed = key ? replayRecord("create:" + key) : null;
    if (replayed) return { status: 200, json: { ok: true, duplicate: true,
      itemKey: replayed.itemKey, collectionKey: replayed.collectionKey || null,
      needsPdfCollectionKey: replayed.needsPdfCollectionKey || null } };
    const item = new Zotero.Item(itemType);
    item.libraryID = Zotero.Libraries.userLibraryID;
    const collection = body.collectionPath ? await ensureCollectionPath(body.collectionPath) : null;
    const needsPdf = body.needsPdf === true ? await ensureNeedsPdfCollection() : null;
    const skip = new Set(["itemType", "creators", "tags", "collections", "id", "attachments"]);
    for (const [field, value] of Object.entries(data)) {
      if (skip.has(field) || value === null || value === undefined || value === "") continue;
      try { item.setField(field, String(value)); } catch (_err) { /* unsupported field */ }
    }
    if (Array.isArray(data.creators) && data.creators.length) item.setCreators(data.creators);
    for (const tag of Array.isArray(data.tags) ? data.tags : []) {
      const name = typeof tag === "string" ? tag : String(tag.tag || "");
      if (name) item.addTag(name);
    }
    if (body.batchTag) item.addTag(String(body.batchTag));
    if (needsPdf) item.addTag("zotbatch:needs-pdf");
    if (collection) item.addToCollection(collection.id);
    if (needsPdf && (!collection || needsPdf.id !== collection.id)) item.addToCollection(needsPdf.id);
    await item.saveTx();
    const record = { itemKey: item.key, collectionKey: collection ? collection.key : null,
      needsPdfCollectionKey: needsPdf ? needsPdf.key : null, createdAt: new Date().toISOString() };
    rememberIdempotency(key ? "create:" + key : "", record);
    return { status: 201, json: { ok: true, duplicate: false,
      itemKey: record.itemKey, collectionKey: record.collectionKey,
      needsPdfCollectionKey: record.needsPdfCollectionKey } };
  }

  function handleOrganizeApply(body) {
    return enqueueWrite(() => applyOperations(body));
  }

  async function applyOperations(body) {
    if (!Array.isArray(body.operations) || !body.operations.length || body.operations.some((op) =>
      !op || typeof op.itemKey !== "string" || !op.itemKey.trim() ||
      !Array.isArray(op.addCollections || []) || !Array.isArray(op.removeCollections || []) ||
      !(op.addCollections || []).every(validPath) || !(op.removeCollections || []).every(validPath))) {
      return { status: 400, json: { error: "valid operations are required" } };
    }
    if (body.allowMove !== true && body.operations.some((op) => (op.removeCollections || []).length)) {
      return { status: 400, json: { error: "allowMove=true is required to remove collections" } };
    }
    const key = typeof body.idempotencyKey === "string" ? body.idempotencyKey.trim() : "";
    if (key) {
      for (const snapshot of snapshots.values()) {
        if (snapshot.key === key) return { status: 200, json: snapshot.result };
      }
    }

    const libraryID = Zotero.Libraries.userLibraryID;
    const inTransaction = typeof Zotero.DB?.executeTransaction === "function";
    const snapshotId = generateToken();
    const entries = new Map();
    const touched = new Map();
    const applied = [];
    const result = { ok: true, applied, snapshotId };

    async function apply() {
      // Resolve every removal before even creating an addition. Capture each
      // item's original membership once, including when several ops target it.
      const plan = [];
      for (const op of body.operations) {
        const item = Zotero.Items.getByLibraryAndKey(libraryID, op.itemKey);
        if (!item || item.libraryID !== libraryID) {
          return { status: 404, json: { error: "itemKey not found in user library" } };
        }
        const remove = [];
        for (const path of op.removeCollections || []) {
          const col = await findCollectionPath(path);
          if (!col) {
            return { status: 400, json: { error: "Collection not found: " + path.join("/") } };
          }
          remove.push(col.id);
        }
        if (!entries.has(op.itemKey)) {
          entries.set(op.itemKey, { itemKey: op.itemKey, before: collectionKeys(item) });
        }
        plan.push({ op, item, remove });
      }

      snapshots.set(snapshotId, { key, entries, result });
      for (const { op, item, remove } of plan) {
        const entry = entries.get(op.itemKey);
        const before = entry.after || entry.before;
        const next = new Set(item.getCollections());
        for (const path of op.addCollections || []) {
          next.add((await ensureCollectionPath(path, inTransaction)).id);
        }
        for (const id of remove) next.delete(id);
        // Record raw IDs before the setter: even a failed save can dirty the cache.
        if (!touched.has(item)) touched.set(item, item.getCollections().slice());
        item.setCollections(Array.from(next));
        await saveObject(item, inTransaction);
        const after = collectionKeys(item);
        entry.after = after;
        applied.push({ itemKey: op.itemKey, added: after.filter((k) => !before.includes(k)),
          removed: before.filter((k) => !after.includes(k)) });
      }
      return { status: 200, json: result };
    }

    try {
      const response = inTransaction ? await Zotero.DB.executeTransaction(apply) : await apply();
      // A failed attempt must not evict a usable snapshot.
      if (snapshots.size > MAX_SNAPSHOTS) snapshots.delete(snapshots.keys().next().value);
      return response;
    } catch (err) {
      snapshots.delete(snapshotId);
      const failed = [];
      for (const [item, ids] of touched) {
        try {
          item.setCollections(ids);
          if (!inTransaction) await item.saveTx();
        } catch (restoreErr) {
          failed.push(item.key);
          Zotero.logError("ZotBatchBridge: failed to restore " + item.key + ": " + restoreErr);
        }
      }
      return { status: 500, json: { error: String(err), restoreFailed: failed } };
    }
  }

  function handleOrganizeUndo(body) {
    return enqueueWrite(() => undoOperations(body));
  }

  async function undoOperations(body) {
    const snapshot = snapshots.get(body.snapshotId);
    if (!snapshot) return { status: 404, json: { error: "snapshotId not found" } };
    const restored = [], conflicts = [];
    const libraryID = Zotero.Libraries.userLibraryID;
    for (const entry of snapshot.entries.values()) {
      const item = Zotero.Items.getByLibraryAndKey(libraryID, entry.itemKey);
      if (!item || item.libraryID !== libraryID ||
          (!body.force && JSON.stringify(collectionKeys(item)) !== JSON.stringify(entry.after))) {
        conflicts.push(entry.itemKey);
        continue;
      }
      const cols = entry.before.map((key) => Zotero.Collections.getByLibraryAndKey(libraryID, key));
      if (cols.some((col) => !col)) { conflicts.push(entry.itemKey); continue; }
      item.setCollections(cols.map((col) => col.id));
      await item.saveTx();
      restored.push(entry.itemKey);
    }
    return { status: 200, json: { ok: true, restored, conflicts } };
  }

  async function handleImportItem(body) {
    const itemData = body.item || {};
    const filePath = String(body.filePath || "").trim();
    const fileName = String(body.fileName || "").trim();
    const attachmentMode = body.attachmentMode === "linked" ? "linked" : "stored";
    const collectionPath = Array.isArray(body.collectionPath) ? body.collectionPath : [];
    const batchTag = String(body.batchTag || "").trim();
    const idempotencyKey = String(body.idempotencyKey || "").trim();

    if (!filePath) {
      return { status: 400, json: { error: "filePath is required" } };
    }

    // Idempotent replay: a retried request must return the original item, never a copy.
    const replayed = idempotencyKey ? replayRecord(idempotencyKey) : null;
    if (replayed) {
      return {
        status: 200,
        json: {
          ok: true,
          duplicate: true,
          itemKey: replayed.itemKey,
          attachmentKey: replayed.attachmentKey,
          attachmentMode,
          collectionKey: replayed.collectionKey || null,
        },
      };
    }

    const exists = await IOUtils.exists(filePath);
    if (!exists) {
      return { status: 404, json: { error: "PDF file not found on disk: " + filePath } };
    }

    const libraryID = Zotero.Libraries.userLibraryID;
    const targetCollection = await ensureCollectionPath(collectionPath);

    const itemType = itemData.itemType || "journalArticle";
    const item = new Zotero.Item(itemType);
    item.libraryID = libraryID;

    let saved = false;
    try {
      const skipKeys = new Set(["itemType", "creators", "tags", "collections", "id"]);
      for (const [k, v] of Object.entries(itemData)) {
        if (skipKeys.has(k) || v === null || v === undefined || v === "") continue;
        try {
          item.setField(k, String(v));
        } catch (_fieldErr) {
          // Ignore fields unsupported by the chosen itemType.
        }
      }

      if (Array.isArray(itemData.creators) && itemData.creators.length > 0) {
        item.setCreators(itemData.creators);
      }

      const tags = Array.isArray(itemData.tags) ? itemData.tags.slice() : [];
      if (batchTag && !tags.some((t) => (typeof t === "string" ? t : t.tag) === batchTag)) {
        tags.push({ tag: batchTag });
      }
      for (const t of tags) {
        const tagStr = typeof t === "string" ? t : String(t.tag || "");
        if (tagStr) item.addTag(tagStr);
      }

      if (targetCollection) {
        item.addToCollection(targetCollection.id);
      }

      await item.saveTx();
      saved = true;

      let attachment = null;
      if (attachmentMode === "linked") {
        attachment = await Zotero.Attachments.linkFromFile({
          file: filePath,
          parentItemID: item.id,
          title: fileName || undefined,
        });
      } else {
        attachment = await Zotero.Attachments.importFromFile({
          file: filePath,
          parentItemID: item.id,
          title: fileName || undefined,
        });
      }

      const record = {
        itemKey: item.key,
        attachmentKey: attachment ? attachment.key : null,
        collectionKey: targetCollection ? targetCollection.key : null,
        createdAt: new Date().toISOString(),
      };
      rememberIdempotency(idempotencyKey, record);

      return {
        status: 201,
        json: {
          ok: true,
          duplicate: false,
          itemKey: record.itemKey,
          attachmentKey: record.attachmentKey,
          attachmentMode,
          collectionKey: record.collectionKey,
        },
      };
    } catch (err) {
      // A half-imported record is worse than a clean failure: undo the parent item so the
      // library never keeps an item without its PDF, and so a retry starts from scratch.
      let rolledBack = false;
      if (saved) {
        try {
          await Zotero.Items.trashTx([item.id]);
          rolledBack = true;
        } catch (trashErr) {
          Zotero.logError("ZotBatchBridge: failed to roll back item " + item.key + ": " + trashErr);
        }
      }
      return {
        status: 500,
        json: { error: String(err), itemKey: saved ? item.key : null, rolledBack },
      };
    }
  }

  async function handleRollback(body) {
    const batchTag = String(body.batchTag || "").trim();
    const dryRun = Boolean(body.dryRun);
    if (!batchTag || !batchTag.startsWith("zotbatch:batch-")) {
      return { status: 400, json: { error: "batchTag must start with 'zotbatch:batch-'" } };
    }

    const s = new Zotero.Search();
    s.libraryID = Zotero.Libraries.userLibraryID;
    s.addCondition("tag", "is", batchTag);
    const ids = await s.search();
    const items = await Zotero.Items.getAsync(ids);
    const keys = items.map((i) => i.key);

    if (!dryRun && ids.length > 0) {
      await Zotero.Items.trashTx(ids);
    }

    return {
      status: 200,
      json: {
        ok: true,
        batchTag,
        dryRun,
        matchedCount: ids.length,
        trashedCount: dryRun ? 0 : ids.length,
        itemKeys: keys,
      },
    };
  }

  async function routeRequest(method, path, headers, bodyText) {
    if (method === "GET" && path === "/health") {
      return {
        status: 200,
        json: {
          ok: true,
          plugin: "zotbatch-bridge",
          version: pluginVersion,
          zoteroVersion: typeof Zotero !== "undefined" ? Zotero.version : "unknown",
          port: activePort,
          idempotencyEntries: idempotency.size,
        },
      };
    }

    if (!verifyAuth(headers)) {
      return { status: 401, json: { error: "Unauthorized: invalid or missing Bearer token" } };
    }

    let parsedBody = {};
    if (bodyText && bodyText.trim()) {
      try {
        parsedBody = JSON.parse(bodyText);
      } catch (err) {
        return { status: 400, json: { error: "Invalid JSON body: " + err } };
      }
    }

    if (method === "POST" && path === "/v1/collections/ensure") {
      const col = await enqueueWrite(() => ensureCollectionPath(parsedBody.collectionPath || []));
      return {
        status: 200,
        json: { ok: true, collectionKey: col ? col.key : null },
      };
    }

    if (method === "POST" && path === "/v1/items/create") return enqueueWrite(() => handleCreateItem(parsedBody));
    if (method === "POST" && path === "/v1/organize/apply") return await handleOrganizeApply(parsedBody);
    if (method === "POST" && path === "/v1/organize/undo") return await handleOrganizeUndo(parsedBody);

    if (method === "POST" && path === "/v1/items/import") {
      return enqueueWrite(() => handleImportItem(parsedBody));
    }

    if (method === "POST" && path === "/v1/batches/rollback") {
      return enqueueWrite(() => handleRollback(parsedBody));
    }

    return { status: 404, json: { error: "Not found: " + method + " " + path } };
  }

  function statusReason(code) {
    const map = {
      200: "OK",
      201: "Created",
      400: "Bad Request",
      401: "Unauthorized",
      404: "Not Found",
      413: "Payload Too Large",
      500: "Internal Server Error",
    };
    return map[code] || "OK";
  }

  function sendHttpResponse(outputStream, status, jsonObj) {
    const payload = new TextEncoder().encode(JSON.stringify(jsonObj));
    const head =
      `HTTP/1.1 ${status} ${statusReason(status)}\r\n` +
      `Content-Type: application/json; charset=utf-8\r\n` +
      `Content-Length: ${payload.byteLength}\r\n` +
      `Connection: close\r\n\r\n`;
    const headBytes = new TextEncoder().encode(head);
    const merged = new Uint8Array(headBytes.byteLength + payload.byteLength);
    merged.set(headBytes, 0);
    merged.set(payload, headBytes.byteLength);

    const bStream = Components.classes["@mozilla.org/binaryoutputstream;1"].createInstance(
      Components.interfaces.nsIBinaryOutputStream
    );
    bStream.setOutputStream(outputStream);
    bStream.writeByteArray(Array.from(merged));
    bStream.close();
  }

  function findHeaderEnd(buf) {
    for (let i = 0; i <= buf.length - 4; i++) {
      if (buf[i] === 13 && buf[i + 1] === 10 && buf[i + 2] === 13 && buf[i + 3] === 10) {
        return i;
      }
    }
    return -1;
  }

  function handleSocketAccepted(_serv, transport) {
    const rawIn = transport.openInputStream(0, 0, 0);
    const rawOut = transport.openOutputStream(0, 0, 0);
    const binIn = Components.classes["@mozilla.org/binaryinputstream;1"].createInstance(
      Components.interfaces.nsIBinaryInputStream
    );
    binIn.setInputStream(rawIn);

    const chunks = [];
    let totalBytes = 0;
    let headerEnd = -1;
    let contentLength = 0;

    function concatChunks() {
      const out = new Uint8Array(totalBytes);
      let offset = 0;
      for (const c of chunks) {
        out.set(c, offset);
        offset += c.length;
      }
      return out;
    }

    const asyncIn = rawIn.QueryInterface(Components.interfaces.nsIAsyncInputStream);
    asyncIn.asyncWait(
      {
        onInputStreamReady(stream) {
          try {
            const avail = stream.available();
            if (avail > 0) {
              const arr = new Uint8Array(binIn.readByteArray(avail));
              chunks.push(arr);
              totalBytes += arr.length;
              if (totalBytes > MAX_BODY_BYTES) {
                sendHttpResponse(rawOut, 413, { error: "Payload too large" });
                rawIn.close();
                return;
              }
            }
            const full = concatChunks();
            if (headerEnd === -1) {
              headerEnd = findHeaderEnd(full);
              if (headerEnd !== -1) {
                const headerStr = new TextDecoder().decode(full.subarray(0, headerEnd));
                const m = headerStr.match(/content-length:\s*(\d+)/i);
                contentLength = m ? parseInt(m[1], 10) : 0;
              }
            }

            if (headerEnd === -1 || full.length < headerEnd + 4 + contentLength) {
              asyncIn.asyncWait(this, 0, 0, Services.tm.currentThread);
              return;
            }

            const headerText = new TextDecoder().decode(full.subarray(0, headerEnd));
            const bodyBytes = full.subarray(headerEnd + 4, headerEnd + 4 + contentLength);
            const bodyText = new TextDecoder().decode(bodyBytes);
            const lines = headerText.split("\r\n");
            const [method, rawPath] = (lines[0] || "GET /").split(" ");
            const path = (rawPath || "/").split("?")[0];
            const headers = {};
            for (let i = 1; i < lines.length; i++) {
              const idx = lines[i].indexOf(":");
              if (idx > 0) {
                headers[lines[i].slice(0, idx).trim().toLowerCase()] = lines[i].slice(idx + 1).trim();
              }
            }

            routeRequest(method, path, headers, bodyText)
              .then((res) => sendHttpResponse(rawOut, res.status, res.json))
              .catch((err) => sendHttpResponse(rawOut, 500, { error: String(err) }))
              .finally(() => {
                try {
                  rawIn.close();
                } catch (_e) {}
              });
          } catch (err) {
            try {
              sendHttpResponse(rawOut, 500, { error: String(err) });
              rawIn.close();
            } catch (_e) {}
          }
        },
      },
      0,
      0,
      Services.tm.currentThread
    );
  }

  return {
    // Exposed for the Node test suite only; the plugin never calls these itself.
    _internals: {
      checkAuth: verifyAuth,
      findHeaderEnd,
      handleImportItem,
      handleCreateItem,
      handleOrganizeApply,
      handleOrganizeUndo,
      handleRollback,
      ensureCollectionPath,
      loadIdempotency,
      setToken(token) {
        authToken = token;
      },
      resetIdempotency() {
        idempotency.clear();
      },
      setVersion(version) {
        pluginVersion = String(version || "unknown");
      },
      routeRequest,
      idempotencySize() {
        return idempotency.size;
      },
    },

    async start(portOrOptions = DEFAULT_PORT) {
      const port = typeof portOrOptions === "number" ? portOrOptions : DEFAULT_PORT;
      if (portOrOptions && typeof portOrOptions === "object") {
        pluginVersion = String(portOrOptions.version || "unknown");
      }
      if (serverSocket) return;
      // 2026-12-09 审核 C3：端口被占时旧版直接 reject ⇒ 插件「装了但没工作」，只在日志留一行。
      //   现在依次试 port / port+1 / port+2，全占用才抛错；token 只在**绑定成功后**才落盘，
      //   免得 CLI 读到一个指向未监听端口的 token。
      let lastErr = null;
      for (let offset = 0; offset < 3; offset++) {
        const candidate = port + offset;
        try {
          const sock = Components.classes["@mozilla.org/network/server-socket;1"].createInstance(
            Components.interfaces.nsIServerSocket
          );
          // loopbackOnly = true -> strictly 127.0.0.1
          sock.init(candidate, true, -1);
          sock.asyncListen({
            onSocketAccepted: handleSocketAccepted,
            onStopListening() {},
          });
          serverSocket = sock;
          activePort = candidate;
          authToken = generateToken();
          await loadIdempotency();
          await persistTokenFile(activePort, authToken);
          Zotero.debug("ZotBatchBridge listening on http://127.0.0.1:" + activePort);
          if (offset > 0) {
            Zotero.logError(
              "ZotBatchBridge: port " + port + " busy, fell back to " + candidate + ". "
            );
          }
          return;
        } catch (err) {
          lastErr = err;
        }
      }
      Zotero.logError(
        "ZotBatchBridge: cannot bind any of ports " + port + "-" + (port + 2) + ": " + lastErr
      );
      throw lastErr;
    },

    stop() {
      if (serverSocket) {
        try {
          serverSocket.close();
        } catch (_e) {}
        serverSocket = null;
      }
      authToken = null;
    },
  };
})();
