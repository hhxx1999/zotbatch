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
        title: `Research paper ${group + 1} with a sufficiently descriptive title`,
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

test("same normalized title with a missing year appears in the separate manual-review bucket", () => {
  const title = "Liquid-state dipolarcaloric refrigeration cycle with nitrate-based salts";
  const result = core.buildPreflight([
    { key: "3YLUMUAE", title, date: "", pdfCount: 1, dateAdded: "2021-01-01" },
    { key: "4XQ6Z2T4", title: `  ${title.toUpperCase()}  `, date: "", pdfCount: 1, dateAdded: "2021-02-01" },
  ]);
  assert.equal(result.exactGroups.length, 0);
  assert.equal(result.reviewGroups.length, 0);
  assert.equal(result.noYearGroups.length, 1);
  const group = result.noYearGroups[0];
  assert.match(group.groupId, /^no-year-/);
  assert.equal(group.selected, false);
  assert.deepEqual(Array.from(group.members, (item) => item.key).sort(), ["3YLUMUAE", "4XQ6Z2T4"]);
  assert.equal(group.keeperKey, "3YLUMUAE");
  const report = core.toMarkdown(result);
  assert.match(report, /## 无年份或跨年份同标题（仅供人工复核）/);
  assert.match(report, /- 匹配依据：同标题 \+ 存在年份缺失或年份不一致/);
});

test("same-title groups route complete same-year matches to review and missing or differing years to no-year", () => {
  const mixedTitle = "Long-term electrochemical carbon capture from diverse CO2 sources with a recirculation mode";
  const crossTitle = "A sufficiently long title shared across different publication years";
  const result = core.buildPreflight([
    { key: "A1", title: "This is a sufficiently long exact DOI paper title", doi: "10.1000/x", date: "" },
    { key: "A2", title: "This is a sufficiently long exact DOI paper title", doi: "10.1000/x", date: "" },
    { key: "B1", title: "Short title", date: "" },
    { key: "B2", title: "Short title", date: "" },
    { key: "S1", title: "A short title", date: "2020" },
    { key: "S2", title: "A short title", date: "2020" },
    { key: "C1", title: "https://example.org/this-is-long-enough.pdf", date: "" },
    { key: "C2", title: "https://example.org/this-is-long-enough.pdf", date: "" },
    { key: "D1", title: "Same long title with both years known", date: "2020" },
    { key: "D2", title: "Same long title with both years known", date: "2021" },
    { key: "E1", title: mixedTitle, date: "2025" },
    { key: "E2", title: mixedTitle, date: "" },
    { key: "F1", title: crossTitle, date: "2020" },
    { key: "F2", title: crossTitle, date: "2021" },
    { key: "H1", title: "Short title", date: "2020" },
    { key: "H2", title: "Short title", date: "2021" },
    { key: "G1", title: "A complete same-year matching research article", date: "2022" },
    { key: "G2", title: "A complete same-year matching research article", date: "2022" },
  ]);
  const keys = (groups) => Array.from(groups, (group) => Array.from(group.members, (item) => item.key).sort());
  assert.deepEqual(keys(result.noYearGroups), [["D1", "D2"], ["E1", "E2"], ["F1", "F2"]]);
  assert.deepEqual(keys(result.reviewGroups), [["G1", "G2"]]);
  const reviewKeys = new Set(result.reviewGroups.flatMap((group) => group.members.map((item) => item.key)));
  assert.ok(result.noYearGroups.every((group) => group.members.every((item) => !reviewKeys.has(item.key))));
  assert.ok(result.noYearGroups.every((group) => group.selected === false));
  assert.ok(result.reviewGroups.every((group) => group.selected === false));
});

test("no-year review warns above 500 groups without truncating", () => {
  const items = [];
  for (let i = 0; i < 501; i++) {
    const title = `Distinct sufficiently long research title number ${i}`;
    items.push({ key: `A${i}`, title, date: "", pdfCount: 1 });
    items.push({ key: `B${i}`, title, date: "", pdfCount: 1 });
  }
  const result = core.buildPreflight(items);
  assert.equal(result.noYearGroups.length, 501);
  assert.match(result.warnings[0], /501 组/);
  assert.match(core.toMarkdown(result), /> 警告：无年份或跨年份同标题复核组共 501 组/);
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

test("C bucket promotion changes only the in-memory selected state", () => {
  const result = core.buildPreflight([
    { key: "A", title: "Exact identifier paper", doi: "10.1000/paper", pdfCount: 0 },
    { key: "C", title: "A short file.pdf", pdfCount: 0 },
  ]);
  const cItem = result.missingPdf.C.find((item) => item.key === "C");
  const aItem = result.missingPdf.A.find((item) => item.key === "A");
  assert.equal(cItem.selected, false);
  assert.equal(core.promoteToCandidate(result, "C"), true);
  assert.equal(cItem.selected, true);
  assert.equal(aItem.selected, true);
  assert.equal(core.promoteToCandidate(result, "unknown"), false);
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
  assert.match(ui, /无年份或跨年份同标题 · 需人工复核/);
  assert.match(ui, /promote-pdf/);
  assert.doesNotMatch(ui, /renderCell\s*\(/);
  assert.doesNotMatch(ui, /dataProvider[\s\S]{0,200}addEventListener/);
  assert.match(ui, /item\.addEventListener\("command", openPanel\)/);
});
