"use strict";

/**
 * Node test harness for the Zotero Bridge plugin.
 *
 * The plugin runs inside Zotero (XPCOM), so these tests substitute a fake `Zotero`
 * global and load the real `bridge-server.js` into a VM context. What is covered here is
 * exactly what can corrupt a user's library: authentication, collection nesting,
 * idempotent replay, and rollback of half-imported items.
 */

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SRC = path.join(__dirname, "..", "bridge-server.js");
const MANIFEST = path.join(__dirname, "..", "manifest.json");

function makeEnv() {
  const db = {
    items: [],
    collections: [],
    trashed: [],
    attachmentCalls: [],
    failAttachment: false,
    persisted: {},
    files: new Set(["/papers/paper.pdf"]),
  };
  let nextId = 0;

  class Collection {
    constructor() {
      this.id = ++nextId;
      this.key = "COL" + this.id;
      this.name = "";
      this.parentID = null;
      this.libraryID = 1;
    }
    async saveTx() {
      db.collections.push(this);
      return this;
    }
  }

  class Item {
    constructor(type) {
      this.itemType = type;
      this.id = ++nextId;
      this.key = "ITEM" + this.id;
      this.fields = {};
      this.tags = [];
      this.collections = [];
      this.creators = [];
    }
    setField(k, v) {
      this.fields[k] = v;
    }
    setCreators(c) {
      this.creators = c;
    }
    addTag(t) {
      this.tags.push(t);
    }
    addToCollection(id) {
      this.collections.push(id);
    }
    async saveTx() {
      db.items.push(this);
      return this;
    }
  }

  const Zotero = {
    version: "8.0-test",
    logError: (msg) => {
      db.lastError = String(msg);
    },
    Libraries: { userLibraryID: 1 },
    Collections: {
      getByParent: (pid) => db.collections.filter((c) => c.parentID === pid),
      getByLibrary: () => db.collections.filter((c) => c.parentID === null),
    },
    Collection,
    Item,
    Attachments: {
      linkFromFile: async (args) => {
        db.attachmentCalls.push({ mode: "linked", ...args });
        if (db.failAttachment) throw new Error("cannot link file");
        return { key: "ATT-L" + args.parentItemID };
      },
      importFromFile: async (args) => {
        db.attachmentCalls.push({ mode: "stored", ...args });
        if (db.failAttachment) throw new Error("cannot copy file");
        return { key: "ATT-S" + args.parentItemID };
      },
    },
    Items: {
      getByLibraryAndKey: (_lib, key) => db.items.find((i) => i.key === key) || null,
      getAsync: async (ids) => ids.map((id) => db.items.find((i) => i.id === id)).filter(Boolean),
      trashTx: async (ids) => {
        db.trashed.push(...ids);
        db.items = db.items.filter((i) => !ids.includes(i.id));
      },
    },
    Search: class {
      constructor() {
        this.criteria = [];
      }
      addCondition(field, op, value) {
        this.criteria.push([field, op, value]);
      }
      async search() {
        const tag = this.criteria[0][2];
        return db.items.filter((i) => i.tags.includes(tag)).map((i) => i.id);
      }
    },
  };

  const IOUtils = {
    exists: async (p) => db.files.has(p),
    readUTF8: async () => JSON.stringify(db.persisted),
    writeUTF8: async (p, data) => {
      db.files.add(p);
      db.persisted[p] = data;
    },
    move: async (from, to) => {
      db.persisted[to] = db.persisted[from];
      db.files.add(to);
    },
    makeDirectory: async () => {},
    setPermissions: async () => {},
  };

  const sandbox = {
    Zotero,
    IOUtils,
    Services: {
      dirsvc: { get: () => ({ path: "/home/tester" }) },
      tm: {},
      console: { logStringMessage() {} },
    },
    Components: { interfaces: { nsIFile: {} }, classes: {} },
    PathUtils: {
      join: (...parts) => parts.join("/").replace(/\/{2,}/g, "/"),
      parent: (p) => p.slice(0, p.lastIndexOf("/")),
    },
    crypto: {
      getRandomValues: (arr) => {
        for (let i = 0; i < arr.length; i++) arr[i] = i % 256;
        return arr;
      },
    },
    TextEncoder,
    TextDecoder,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(SRC, "utf8"), sandbox, { filename: "bridge-server.js" });

  return { bridge: sandbox.ZotBatchBridge, db, sandbox };
}

const IMPORT_BODY = {
  item: { itemType: "journalArticle", title: "Attention Is All You Need", DOI: "10.1/x", creators: [{ firstName: "A", lastName: "V" }] },
  filePath: "/papers/paper.pdf",
  fileName: "paper.pdf",
  attachmentMode: "stored",
  collectionPath: ["Lab", "2026", "NLP"],
  batchTag: "zotbatch:batch-b0001",
  idempotencyKey: "zotbatch:batch-b0001:" + "a".repeat(64),
};

test("auth accepts only the configured bearer token", () => {
  const { bridge } = makeEnv();
  const internals = bridge._internals;
  internals.setToken("deadbeef");
  assert.equal(internals.checkAuth({ authorization: "Bearer deadbeef" }), true);
  assert.equal(internals.checkAuth({ authorization: "Bearer cafebabe" }), false);
  assert.equal(internals.checkAuth({ authorization: "Basic deadbeef" }), false);
  assert.equal(internals.checkAuth({}), false);
});

test("collections are created as a real nested path", async () => {
  const { bridge, db } = makeEnv();
  const leaf = await bridge._internals.ensureCollectionPath(["Lab", "2026", "NLP"]);
  assert.equal(db.collections.length, 3);
  assert.equal(db.collections[0].parentID, null);
  assert.equal(db.collections[1].parentID, db.collections[0].id);
  assert.equal(db.collections[2].parentID, db.collections[1].id);
  assert.equal(leaf.name, "NLP");
});

test("import creates one item with its attachment and remembers the key", async () => {
  const { bridge, db } = makeEnv();
  const res = await bridge._internals.handleImportItem({ ...IMPORT_BODY });

  assert.equal(res.status, 201);
  assert.equal(res.json.duplicate, false);
  assert.equal(db.items.length, 1);
  assert.equal(db.attachmentCalls.length, 1);
  assert.equal(db.attachmentCalls[0].mode, "stored");
  assert.equal(db.items[0].tags.includes("zotbatch:batch-b0001"), true);
  assert.equal(bridge._internals.idempotencySize(), 1);
});

test("replaying the same idempotency key creates nothing and returns the original keys", async () => {
  const { bridge, db } = makeEnv();
  const first = await bridge._internals.handleImportItem({ ...IMPORT_BODY });
  const second = await bridge._internals.handleImportItem({ ...IMPORT_BODY });

  assert.equal(first.status, 201);
  assert.equal(second.status, 200);
  assert.equal(second.json.duplicate, true);
  assert.equal(second.json.itemKey, first.json.itemKey);
  assert.equal(second.json.attachmentKey, first.json.attachmentKey);
  assert.equal(db.items.length, 1, "a retry must not create a second item");
  assert.equal(db.attachmentCalls.length, 1, "a retry must not attach the PDF twice");
});

test("a deleted item is allowed to be imported again under the same key", async () => {
  const { bridge, db } = makeEnv();
  await bridge._internals.handleImportItem({ ...IMPORT_BODY });
  db.items.length = 0; // user emptied the trash / deleted the record

  const again = await bridge._internals.handleImportItem({ ...IMPORT_BODY });

  assert.equal(again.status, 201);
  assert.equal(again.json.duplicate, false);
  assert.equal(db.items.length, 1);
});

test("attachment failure rolls the parent item back and forgets the key", async () => {
  const { bridge, db } = makeEnv();
  db.failAttachment = true;

  const res = await bridge._internals.handleImportItem({ ...IMPORT_BODY });

  assert.equal(res.status, 500);
  assert.equal(res.json.rolledBack, true);
  assert.equal(db.trashed.length, 1, "the parent item must be trashed");
  assert.equal(db.items.length, 0, "no half-imported record may survive");
  assert.equal(bridge._internals.idempotencySize(), 0, "a failed import must not be replayed later");
});

test("rollback refuses a tag that is not a zotbatch batch tag", async () => {
  const { bridge } = makeEnv();
  const bad = await bridge._internals.handleRollback({ batchTag: "my-random-tag" });
  assert.equal(bad.status, 400);
  assert.match(bad.json.error, /zotbatch:batch-/);
});

test("rollback only trashes items carrying the exact batch tag", async () => {
  const { bridge, db } = makeEnv();
  await bridge._internals.handleImportItem({ ...IMPORT_BODY });

  const dry = await bridge._internals.handleRollback({ batchTag: "zotbatch:batch-b0001", dryRun: true });
  assert.equal(dry.json.matchedCount, 1);
  assert.equal(dry.json.trashedCount, 0);
  assert.equal(db.trashed.length, 0, "dry-run must not trash anything");

  const real = await bridge._internals.handleRollback({ batchTag: "zotbatch:batch-b0001", dryRun: false });
  assert.equal(real.json.trashedCount, 1);
  assert.equal(db.trashed.length, 1);
});

test("header terminator detection is exact", () => {
  const { bridge } = makeEnv();
  assert.equal(bridge._internals.findHeaderEnd(new Uint8Array([13, 10, 13, 10])), 0);
  assert.equal(bridge._internals.findHeaderEnd(new Uint8Array([65, 13, 10, 13, 10])), 1);
  assert.equal(bridge._internals.findHeaderEnd(new Uint8Array([13, 10, 13])), -1);
});

test("health version is injected from the plugin manifest version", async () => {
  const { bridge } = makeEnv();
  const { version } = JSON.parse(fs.readFileSync(MANIFEST, "utf8"));
  const bootstrap = fs.readFileSync(path.join(__dirname, "..", "bootstrap.js"), "utf8");
  assert.match(bootstrap, /startup\(\{ rootURI, version \}\)/);
  assert.match(bootstrap, /ZotBatchBridge\.start\(\{ version \}\)/);
  bridge._internals.setVersion(version);
  const response = await bridge._internals.routeRequest("GET", "/health", {}, "");
  assert.equal(response.status, 200);
  assert.equal(response.json.version, version);
});
