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
  let tokenCounter = 0;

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
      if (!this.collections.includes(id)) this.collections.push(id);
    }
    getCollections() { return this.collections.slice(); }
    setCollections(ids) { this.collections = ids.slice(); }
    removeFromCollection(id) { this.collections = this.collections.filter((x) => x !== id); }
    async saveTx() {
      if (!db.items.includes(this)) db.items.push(this);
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
      get: (id) => db.collections.find((c) => c.id === id) || null,
      getByLibraryAndKey: (_lib, key) => db.collections.find((c) => c.key === key) || null,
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
        new DataView(arr.buffer).setUint32(0, ++tokenCounter);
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


test("items/create saves metadata only with tags and collection", async () => {
  const { bridge, db } = makeEnv();
  const res = await bridge._internals.handleCreateItem({
    item: { title: "Paper", tags: ["review"] }, batchTag: "zotbatch:batch-x",
    collectionPath: ["Lab", "Reading"]
  });
  assert.equal(res.status, 201);
  assert.equal(db.items.length, 1);
  assert.deepEqual(db.items[0].tags, ["review", "zotbatch:batch-x"]);
  assert.equal(db.items[0].fields.title, "Paper");
  assert.equal(db.items[0].collections.length, 1);
  assert.equal(db.attachmentCalls.length, 0);
  assert.equal(res.json.collectionKey, db.collections.at(-1).key);
});

test("items/create replays idempotency key without another item", async () => {
  const { bridge, db } = makeEnv();
  const body = { item: { title: "Paper" }, idempotencyKey: "create-1" };
  const first = await bridge._internals.handleCreateItem(body);
  const second = await bridge._internals.handleCreateItem(body);
  assert.equal(second.json.duplicate, true);
  assert.equal(second.json.itemKey, first.json.itemKey);
  assert.equal(db.items.length, 1);
});

test("items/create puts needsPdf item in root Needs PDF collection", async () => {
  const { bridge, db } = makeEnv();
  const res = await bridge._internals.handleCreateItem({
    item: { title: "No PDF" }, needsPdf: true, collectionPath: ["Lab"]
  });
  const needs = db.collections.find((c) => c.name === "Needs PDF");
  assert.equal(needs.parentID, null);
  assert.equal(res.json.needsPdfCollectionKey, needs.key);
  assert.ok(db.items[0].collections.includes(needs.id));
  assert.ok(db.items[0].tags.includes("zotbatch:needs-pdf"));
});

test("organize/apply adds by default and rejects removal without allowMove", async () => {
  const { bridge, db } = makeEnv();
  const created = await bridge._internals.handleCreateItem({ item: { title: "Paper" },
    collectionPath: ["Original"] });
  const itemKey = created.json.itemKey;
  const rejected = await bridge._internals.handleOrganizeApply({ operations: [{
    itemKey, removeCollections: [["Original"]]
  }] });
  assert.equal(rejected.status, 400);
  assert.equal(db.items[0].collections.length, 1);
  const added = await bridge._internals.handleOrganizeApply({ operations: [{
    itemKey, addCollections: [["New"]]
  }] });
  assert.equal(added.status, 200);
  assert.equal(db.items[0].collections.length, 2);
  assert.deepEqual(Array.from(added.json.applied[0].removed), []);
});

test("organize/undo restores before, skips conflict, then force restores", async () => {
  const { bridge, db } = makeEnv();
  const created = await bridge._internals.handleCreateItem({ item: { title: "Paper" },
    collectionPath: ["Original"] });
  const itemKey = created.json.itemKey;
  const applied = await bridge._internals.handleOrganizeApply({ allowMove: true, operations: [{
    itemKey, addCollections: [["New"]], removeCollections: [["Original"]]
  }] });
  assert.equal(applied.status, 200);
  assert.equal(applied.json.applied[0].removed.length, 1);
  const snapshotId = applied.json.snapshotId;
  const undo = await bridge._internals.handleOrganizeUndo({ snapshotId });
  assert.deepEqual(Array.from(undo.json.restored), [itemKey]);
  assert.deepEqual(db.items[0].collections, [db.collections[0].id]);
  const again = await bridge._internals.handleOrganizeApply({ operations: [{
    itemKey, addCollections: [["New"]]
  }] });
  db.items[0].addToCollection((await bridge._internals.ensureCollectionPath(["Manual"])).id);
  const conflict = await bridge._internals.handleOrganizeUndo({ snapshotId: again.json.snapshotId });
  assert.deepEqual(Array.from(conflict.json.conflicts), [itemKey]);
  assert.ok(db.items[0].collections.includes(db.collections.at(-1).id));
  const forced = await bridge._internals.handleOrganizeUndo({
    snapshotId: again.json.snapshotId, force: true
  });
  assert.deepEqual(Array.from(forced.json.restored), [itemKey]);
  assert.deepEqual(db.items[0].collections, [db.collections[0].id]);
  assert.equal((await bridge._internals.handleOrganizeUndo({ snapshotId: "missing" })).status, 404);
});


test("new endpoints are routed behind Bearer authentication", async () => {
  const { bridge } = makeEnv();
  bridge._internals.setToken("secret");
  const unauthorized = await bridge._internals.routeRequest("POST", "/v1/items/create", {},
    JSON.stringify({ item: { title: "Paper" } }));
  assert.equal(unauthorized.status, 401);
  const created = await bridge._internals.routeRequest("POST", "/v1/items/create",
    { authorization: "Bearer secret" }, JSON.stringify({ item: { title: "Paper" } }));
  assert.equal(created.status, 201);
  const applied = await bridge._internals.routeRequest("POST", "/v1/organize/apply",
    { authorization: "Bearer secret" }, JSON.stringify({ operations: [{
      itemKey: created.json.itemKey, addCollections: [["Reading"]]
    }] }));
  assert.equal(applied.status, 200);
  const undone = await bridge._internals.routeRequest("POST", "/v1/organize/undo",
    { authorization: "Bearer secret" }, JSON.stringify({ snapshotId: applied.json.snapshotId }));
  assert.deepEqual(Array.from(undone.json.restored), [created.json.itemKey]);
});

test("items/create rejects invalid itemType and batchTag before creating anything", async () => {
  const { bridge, db } = makeEnv();
  const create = bridge._internals.handleCreateItem;
  for (const itemType of ["note", "attachment", "annotation", "bogus", "", null, ["book"]]) {
    const result = await create({ item: { itemType }, collectionPath: ["New"] });
    assert.equal(result.status, 400);
    assert.match(result.json.error, /itemType/);
  }
  for (const batchTag of ["ordinary", "zotbatch:other", "", null, 42]) {
    const result = await create({ item: {}, batchTag, needsPdf: true });
    assert.equal(result.status, 400);
    assert.match(result.json.error, /zotbatch:batch-/);
  }
  assert.equal(db.items.length, 0);
  assert.equal(db.collections.length, 0);
  for (const itemType of ["book", "preprint", "conferencePaper", "thesis"]) {
    assert.equal((await create({ item: { itemType } })).status, 201);
  }
});

async function organizeFixture() {
  const { bridge, db, sandbox } = makeEnv();
  const api = bridge._internals;
  for (const title of ["One", "Two"]) {
    await api.handleCreateItem({ item: { title }, collectionPath: ["Original"] });
  }
  const operations = db.items.map((item) => ({
    itemKey: item.key, addCollections: [["New"]], removeCollections: [["Original"]]
  }));
  return { api, db, sandbox, body: { allowMove: true, operations } };
}

test("organize/apply rejects a missing removal path before any write", async () => {
  const { api, db, body } = await organizeFixture();
  body.operations[1].removeCollections.push(["Original", "Missing"]);
  const before = db.items.map((item) => item.getCollections());
  let saves = 0;
  for (const item of db.items) item.saveTx = async () => { saves++; };
  const result = await api.handleOrganizeApply(body);
  assert.equal(result.status, 400);
  assert.match(result.json.error, /Original\/Missing/);
  assert.equal(saves, 0);
  assert.deepEqual(db.collections.map((col) => col.name), ["Original"]);
  assert.deepEqual(db.items.map((item) => item.getCollections()), before);
});

test("organize/apply restores saved and failing items after the second saveTx throws", async () => {
  const { api, db, body } = await organizeFixture();
  const before = db.items.map((item) => Array.from(item.getCollections()));
  const persisted = before.slice();
  let saves = 0;
  db.items.forEach((item, index) => {
    item.saveTx = async () => {
      persisted[index] = Array.from(item.getCollections());
      if (++saves === 2) throw new Error("second save failed");
    };
  });
  body.idempotencyKey = "retry";
  const result = await api.handleOrganizeApply(body);
  assert.equal(result.status, 500);
  assert.match(result.json.error, /second save failed/);
  assert.deepEqual(db.items.map((item) => Array.from(item.getCollections())), before);
  assert.deepEqual(persisted, before);
  const retry = await api.handleOrganizeApply(body);
  assert.equal(retry.status, 200);
  assert.equal(retry.json.applied.length, 2);
});

test("organize/apply uses save inside a transaction and restores cached items on abort", async () => {
  const { api, db, body, sandbox } = await organizeFixture();
  const { Zotero } = sandbox;
  const calls = [];
  Zotero.DB = { async executeTransaction(run) {
    calls.push("begin");
    await run();
    throw new Error("commit failed");
  } };
  Zotero.Collection.prototype.save = async function () {
    calls.push("collection");
    db.collections.push(this);
  };
  Zotero.Item.prototype.save = async () => { calls.push("item"); };
  const result = await api.handleOrganizeApply(body);
  assert.equal(result.status, 500);
  assert.match(result.json.error, /commit failed/);
  assert.deepEqual(calls, ["begin", "collection", "item", "item"]);
  for (const item of db.items) assert.deepEqual(Array.from(item.getCollections()), [db.collections[0].id]);
});

test("organize/apply replays concurrent and later requests without saving twice", async () => {
  const { api, db, body } = await organizeFixture();
  body.idempotencyKey = "same";
  let saves = 0;
  for (const item of db.items) item.saveTx = async () => { saves++; };
  const [first, replay] = await Promise.all([
    api.handleOrganizeApply(body), api.handleOrganizeApply(body)
  ]);
  assert.equal(first.status, 200);
  assert.ok(first.json.snapshotId);
  assert.deepEqual(replay.json, first.json);
  assert.deepEqual((await api.handleOrganizeApply(body)).json, first.json);
  assert.equal(saves, 2);
});

test("organize serializes concurrent applies and undo in request order", async () => {
  const { api, db, body } = await organizeFixture();
  const item = db.items[0];
  const first = await api.handleOrganizeApply(body);
  const writes = [];
  item.saveTx = async () => {
    writes.push("start");
    await new Promise((resolve) => setImmediate(resolve));
    writes.push("end");
  };
  const add = (name) => api.handleOrganizeApply({
    operations: [{ itemKey: item.key, addCollections: [[name]] }]
  });
  const [a, b, undo] = await Promise.all([
    add("A"), add("B"), api.handleOrganizeUndo({ snapshotId: first.json.snapshotId, force: true })
  ]);
  assert.deepEqual([a.status, b.status, undo.status], [200, 200, 200]);
  assert.notEqual(a.json.snapshotId, b.json.snapshotId);
  assert.deepEqual(writes, ["start", "end", "start", "end", "start", "end"]);
  assert.deepEqual(Array.from(item.getCollections()), [db.collections[0].id]);
});

test("organize ignores unknown collection IDs when computing key differences", async () => {
  const { api, db, body } = await organizeFixture();
  db.items[0].addToCollection(999);
  const result = await api.handleOrganizeApply(body);
  assert.equal(result.status, 200);
  assert.deepEqual(Array.from(result.json.applied[0].removed), [db.collections[0].key]);
  assert.ok(db.items[0].getCollections().includes(999));
});

test("organize snapshots evict the oldest entry and its replay key after 500 successes", async () => {
  const { api, db } = await organizeFixture();
  const operations = [{ itemKey: db.items[0].key }];
  const request = { operations, idempotencyKey: "oldest" };
  const first = await api.handleOrganizeApply(request);
  const second = await api.handleOrganizeApply({ operations });
  for (let i = 0; i < 499; i++) {
    assert.equal((await api.handleOrganizeApply({ operations })).status, 200);
  }
  assert.equal((await api.handleOrganizeUndo(first.json)).status, 404);
  assert.equal((await api.handleOrganizeUndo(second.json)).status, 200);
  assert.notEqual((await api.handleOrganizeApply(request)).json.snapshotId, first.json.snapshotId);
});

test("organize commits repeated operations in one transaction and undoes to original", async () => {
  const { api, db, sandbox } = await organizeFixture();
  const { Zotero } = sandbox;
  const itemKey = db.items[0].key;
  const original = db.collections[0].id;
  let transactions = 0;
  Zotero.DB = { async executeTransaction(run) {
    transactions++;
    return await run();
  } };
  Zotero.Collection.prototype.save = async function () { db.collections.push(this); };
  Zotero.Item.prototype.save = async () => {};
  const result = await api.handleOrganizeApply({
    allowMove: true, operations: [
      { itemKey, addCollections: [["A"]] },
      { itemKey, addCollections: [["B"]], removeCollections: [["Original"]] }
    ]
  });
  assert.equal(result.status, 200);
  assert.equal(transactions, 1);
  assert.equal(result.json.applied.length, 2);
  assert.deepEqual(Array.from(result.json.applied[1].added), [db.collections[2].key]);
  const undo = await api.handleOrganizeUndo({ snapshotId: result.json.snapshotId });
  assert.deepEqual(Array.from(undo.json.restored), [itemKey]);
  assert.deepEqual(Array.from(db.items[0].getCollections()), [original]);
});
