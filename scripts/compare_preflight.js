#!/usr/bin/env node
"use strict";

const fs = require("node:fs");

function expectedGroups(value) {
  const groups = Array.isArray(value) ? value : value && value.groups;
  if (!Array.isArray(groups)) throw new Error("expected JSON must be an array or { groups: [...] }");
  return groups.map((group) => ({
    keep: String(group.keep || group.keeperKey || ""),
    losers: (group.losers || group.loserKeys || []).map(String).sort(),
  })).map((group) => ({ ...group, signature: [group.keep, ...group.losers].sort().join("|") }));
}

function reportGroups(markdown) {
  const lines = String(markdown).split(/\r?\n/);
  const groups = [];
  let current = null;
  for (const line of lines) {
    if (/^### /.test(line)) {
      if (current && current.members.length) groups.push(current);
      current = { keeper: "", members: [] };
      continue;
    }
    if (!current) continue;
    const keep = line.match(/^- 保留项：([^\s]+)/);
    if (keep) current.keeper = keep[1];
    const member = line.match(/^- (?:保留|并入)：([A-Z0-9]+)｜/);
    if (member) current.members.push(member[1]);
  }
  if (current && current.members.length) groups.push(current);
  return groups.map((group) => ({
    keep: group.keeper,
    losers: group.members.filter((key) => key !== group.keeper).sort(),
    signature: group.members.slice().sort().join("|"),
  }));
}

function compare(expected, actualMarkdown) {
  const exp = expectedGroups(expected);
  const act = reportGroups(actualMarkdown);
  const actualBySignature = new Map(act.map((group) => [group.signature, group]));
  const expectedBySignature = new Map(exp.map((group) => [group.signature, group]));
  const differences = [];
  for (const group of exp) {
    const actual = actualBySignature.get(group.signature);
    if (!actual) {
      differences.push(`缺少预期组 ${group.signature}`);
      continue;
    }
    if (group.keep !== actual.keep) differences.push(`保留项不同 ${group.signature}: expected=${group.keep}, actual=${actual.keep}`);
    if (group.losers.join("|") !== actual.losers.join("|")) differences.push(`并入项不同 ${group.signature}: expected=${group.losers.join(",")}, actual=${actual.losers.join(",")}`);
  }
  for (const group of act) if (!expectedBySignature.has(group.signature)) differences.push(`出现额外组 ${group.signature}`);
  return { expectedCount: exp.length, actualCount: act.length, differences };
}

function main(argv) {
  if (argv.length !== 2) {
    process.stderr.write("Usage: node scripts/compare_preflight.js <expected-groups.json> <preflight-report.md>\n");
    return 2;
  }
  try {
    const result = compare(JSON.parse(fs.readFileSync(argv[0], "utf8")), fs.readFileSync(argv[1], "utf8"));
    process.stdout.write(`expected=${result.expectedCount} actual=${result.actualCount}\n`);
    if (result.differences.length) {
      for (const difference of result.differences) process.stdout.write(`DIFF ${difference}\n`);
      return 1;
    }
    process.stdout.write("MATCH\n");
    return 0;
  } catch (err) {
    process.stderr.write(`ERROR ${err.message || err}\n`);
    return 2;
  }
}

if (require.main === module) process.exitCode = main(process.argv.slice(2));
module.exports = { compare, expectedGroups, reportGroups, main };
