"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { spawnSync } = require("node:child_process");
const { compare } = require("../../scripts/compare_preflight.js");

const ROOT = path.join(__dirname, "..");
const sandbox = { console };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(ROOT, "preflight", "core.js"), "utf8"), sandbox);
const core = sandbox.ZotBatchPreflightCore;

test("year extraction only accepts the specified four-digit year range", () => {
  assert.equal(core.extractYear("2019-06/2"), "2019");
  assert.equal(core.extractYear("5/20"), "");
  assert.equal(core.extractYear("1949"), "");
  assert.equal(core.extractYear("2031"), "2031");
  assert.equal(core.extractYear("2040"), "");
});

test("exact DOI and arXiv groups plus title-year review reproduce the 94-group shape", () => {
  const fixture = [];
  let serial = 0;
  const sizes = Array(83).fill(2).concat(Array(9).fill(3), [4, 5]);
  for (let group = 0; group < sizes.length; group++) {
    const isExact = group < 88;
    for (let j = 0; j < sizes[group]; j++) {
      serial++;
      fixture.push({
        key: `K${serial}`,
        title: `Research paper ${group + 1}`,
        date: "2021",
        authorCount: 1,
        doi: isExact ? `10.1000/example.${group}` : "",
        userNoteCount: group < 4 && j === 1 ? 1 : 0,
        pdfCount: j % 2,
        dateAdded: `2021-01-${String(j + 1).padStart(2, "0")}`,
      });
    }
  }
  const result = core.buildPreflight(fixture);
  assert.equal(result.exactGroups.length, 88);
  assert.equal(result.reviewGroups.length, 6);
  assert.equal(result.exactGroups.length + result.reviewGroups.length, 94);
  assert.equal(result.exactGroups.reduce((n, group) => n + group.members.length, 0) + result.reviewGroups.reduce((n, group) => n + group.members.length, 0), 202);
  assert.equal(result.exactGroups.filter((group) => group.pinned).length, 4);
  assert.ok(result.reviewGroups.every((group) => group.selected === false));
});

test("DOI/arXiv transitive matches collapse into one exact group", () => {
  const result = core.buildPreflight([
    { key: "A", title: "Paper A", doi: "10.1000/x", date: "2020" },
    { key: "B", title: "Paper B", doi: "https://doi.org/10.1000/x", arxiv: "arXiv:2401.00001v1", date: "2020" },
    { key: "C", title: "Paper C", arxiv: "2401.00001v2", date: "2020" },
  ]);
  assert.equal(result.exactGroups.length, 1);
  assert.deepEqual(Array.from(result.exactGroups[0].members, (item) => item.key).sort(), ["A", "B", "C"]);
});

test("missing PDF items are assigned to exact-id, title-only, and junk buckets", () => {
  const result = core.buildPreflight([
    { key: "A", title: "Valid paper", doi: "10.1000/paper", date: "2022", pdfCount: 0 },
    { key: "B", title: "A real research title", authorCount: 1, date: "2021", pdfCount: 0 },
    { key: "C", title: "https://example.org/file.pdf", pdfCount: 0 },
    { key: "D", title: "A real research title", authorCount: 1, date: "2021", pdfCount: 1 },
  ]);
  assert.equal(result.missingPdf.A.length, 1);
  assert.equal(result.missingPdf.B.length, 1);
  assert.equal(result.missingPdf.C.length, 1);
  assert.equal(result.missingPdf.A[0].selected, true);
  assert.equal(result.missingPdf.B[0].selected, false);
  assert.equal(result.missingPdf.C[0].selected, false);
});

test("keeper choice and selection alter only the in-memory Markdown report", () => {
  const result = core.buildPreflight([
    { key: "A", title: "paper", doi: "10.1000/x", collectionCount: 0 },
    { key: "B", title: "paper", doi: "10.1000/x", collectionCount: 1 },
  ]);
  const group = result.exactGroups[0];
  assert.equal(group.keeperKey, "B");
  group.keeperKey = "A";
  group.selected = false;
  const report = core.toMarkdown(result);
  assert.match(report, /保留项：A/);
  assert.match(report, /已勾选：否/);
  assert.match(report, /未修改 Zotero 文库/);
});

test("preflight comparison passes exact keep/loser mapping and flags a mutated keeper", () => {
  const result = core.buildPreflight([
    { key: "AAA11111", title: "paper", doi: "10.1000/x", collectionCount: 0 },
    { key: "BBB22222", title: "paper", doi: "10.1000/x", collectionCount: 1 },
  ]);
  const markdown = core.toMarkdown(result);
  const expected = [{ key: "10.1000/x", keep: "BBB22222", losers: ["AAA11111"] }];
  assert.deepEqual(compare(expected, markdown).differences, []);

  const wrongKeep = [{ ...expected[0], keep: "AAA11111", losers: ["BBB22222"] }];
  const temp = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "zbp-compare-"));
  try {
    const expectedPath = path.join(temp, "expected.json");
    const reportPath = path.join(temp, "actual.md");
    fs.writeFileSync(expectedPath, JSON.stringify(wrongKeep));
    fs.writeFileSync(reportPath, markdown);
    const cli = spawnSync(process.execPath, [path.join(__dirname, "..", "..", "scripts", "compare_preflight.js"), expectedPath, reportPath], { encoding: "utf8" });
    assert.equal(cli.status, 1);
    assert.match(cli.stdout, /保留项不同/);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test("dataProvider is a synchronous in-memory lookup", () => {
  const fn = core.dataProvider;
  assert.equal(fn({ title: "Title" }, "title"), "Title");
  assert.equal(fn({ title: "Title" }, "missing"), "");
  const source = fs.readFileSync(path.join(ROOT, "preflight", "core.js"), "utf8");
  const body = source.match(/function dataProvider\(row, field\) \{([\s\S]*?)\n  \}/)[1];
  assert.doesNotMatch(body, /\basync\b|await|SQL|IOUtils|readFile|queryAsync/);
});

test("preflight UI delegates clicks at the root and contains no per-cell listeners", () => {
  const ui = fs.readFileSync(path.join(ROOT, "preflight", "ui.js"), "utf8");
  assert.match(ui, /panel\.addEventListener\("click", onRootClick\)/);
  assert.match(ui, /panel\.addEventListener\("change", onRootChange\)/);
  assert.doesNotMatch(ui, /renderCell\s*\(/);
  assert.doesNotMatch(ui, /dataProvider[\s\S]{0,200}addEventListener/);
  assert.match(ui, /item\.addEventListener\("command", openPanel\)/);
});
