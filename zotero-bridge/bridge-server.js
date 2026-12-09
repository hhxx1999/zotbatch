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
  const PLUGIN_VERSION = "0.1.0";
  const MAX_BODY_BYTES = 2 * 1024 * 1024; // 2 MB metadata JSON cap

  let serverSocket = null;
  let authToken = null;
  let activePort = DEFAULT_PORT;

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
          version: PLUGIN_VERSION,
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

  async function ensureCollectionPath(collectionPath) {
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
        found = new Zotero.Collection();
        found.libraryID = libraryID;
        found.name = name;
        if (parentID) {
          found.parentID = parentID;
        }
        await found.saveTx();
      }
      current = found;
      parentID = found.id;
    }
    return current;
  }

  async function handleImportItem(body) {
    const itemData = body.item || {};
    const filePath = String(body.filePath || "").trim();
    const fileName = String(body.fileName || "").trim();
    const attachmentMode = body.attachmentMode === "linked" ? "linked" : "stored";
    const collectionPath = Array.isArray(body.collectionPath) ? body.collectionPath : [];
    const batchTag = String(body.batchTag || "").trim();

    if (!filePath) {
      return { status: 400, json: { error: "filePath is required" } };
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

    return {
      status: 201,
      json: {
        ok: true,
        itemKey: item.key,
        attachmentKey: attachment ? attachment.key : null,
        attachmentMode,
        collectionKey: targetCollection ? targetCollection.key : null,
      },
    };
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
          version: PLUGIN_VERSION,
          zoteroVersion: typeof Zotero !== "undefined" ? Zotero.version : "unknown",
          port: activePort,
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
      const col = await ensureCollectionPath(parsedBody.collectionPath || []);
      return {
        status: 200,
        json: { ok: true, collectionKey: col ? col.key : null },
      };
    }

    if (method === "POST" && path === "/v1/items/import") {
      return await handleImportItem(parsedBody);
    }

    if (method === "POST" && path === "/v1/batches/rollback") {
      return await handleRollback(parsedBody);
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

    function findHeaderEnd(buf) {
      for (let i = 0; i <= buf.length - 4; i++) {
        if (buf[i] === 13 && buf[i + 1] === 10 && buf[i + 2] === 13 && buf[i + 3] === 10) {
          return i;
        }
      }
      return -1;
    }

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
    async start(port = DEFAULT_PORT) {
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
