/* global Zotero */
"use strict";

var ZotBatchPreflightCore = (function () {
  const YEAR_RE = /\b(19[5-9]\d|20[0-3]\d)\b/;
  const DOI_RE = /10\.\d{4,9}\/[^\s<>"{}]+/i;
  const ARXIV_RE = /(?:arxiv\s*:\s*)?(\d{4}\.\d{4,5})(?:v\d+)?/i;

  function extractYear(value) {
    const match = String(value || "").match(YEAR_RE);
    return match ? match[1] : "";
  }

  function normalizeTitle(value) {
    return String(value || "").normalize("NFKC").toLocaleLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  }

  function normalizeDoi(value) {
    const text = String(value || "").trim().replace(/^(?:https?:\/\/)?(?:dx\.)?doi\.org\//i, "").replace(/^doi\s*:\s*/i, "");
    const match = text.match(DOI_RE);
    return match ? match[0].replace(/[.,;:)\]}]+$/g, "").toLocaleLowerCase() : "";
  }

  function normalizeArxiv(value) {
    const match = String(value || "").match(ARXIV_RE);
    return match ? match[1].toLocaleLowerCase() : "";
  }

  function isGarbageTitle(title, hasAuthor = false) {
    const value = String(title || "").trim();
    if (!value) return true;
    if (/^https?:\/\//i.test(value) || /\.(?:pdf|html?)$/i.test(value)) return true;
    if (/(?:moesm|\besm\b|\bsi[\s_-]|supporting)/i.test(value)) return true;
    if (!hasAuthor && value.length < 8 && /^[\p{L}\p{N}_-]+$/u.test(value)) return true;
    return false;
  }

  function compareKeepScore(a, b) {
    const fields = ["collectionCount", "userNoteCount", "annotationCount", "pdfCount", "metadataScore"];
    for (const field of fields) {
      const delta = Number(b[field] || 0) - Number(a[field] || 0);
      if (delta) return delta;
    }
    return String(a.dateAdded || "").localeCompare(String(b.dateAdded || "")) || String(a.key).localeCompare(String(b.key));
  }

  function buildPreflight(inputItems) {
    const items = inputItems.map((item) => ({
      ...item,
      key: String(item.key || ""),
      title: String(item.title || ""),
      year: extractYear(item.year || item.date || ""),
      doi: normalizeDoi(item.doi || item.DOI || ""),
      arxivId: normalizeArxiv(item.arxivId || item.arxiv || item.extra || item.url || ""),
      pdfCount: Number(item.pdfCount || 0),
      userNoteCount: Number(item.userNoteCount || 0),
      annotationCount: Number(item.annotationCount || 0),
      collectionCount: Number(item.collectionCount || 0),
      metadataScore: Number(item.metadataScore || 0),
      selected: true,
    }));
    const parent = items.map((_item, index) => index);
    const find = (index) => {
      while (parent[index] !== index) {
        parent[index] = parent[parent[index]];
        index = parent[index];
      }
      return index;
    };
    const union = (a, b) => {
      const ra = find(a), rb = find(b);
      if (ra !== rb) parent[rb] = ra;
    };
    const indexes = { doi: new Map(), arxiv: new Map() };
    items.forEach((item, index) => {
      for (const [kind, value] of [["doi", item.doi], ["arxiv", item.arxivId]]) {
        if (!value) continue;
        if (indexes[kind].has(value)) union(index, indexes[kind].get(value));
        else indexes[kind].set(value, index);
      }
    });
    const components = new Map();
    items.forEach((item, index) => {
      const root = find(index);
      if (!components.has(root)) components.set(root, []);
      components.get(root).push(item);
    });
    const exactGroups = [];
    const exactKeys = new Set();
    for (const members of components.values()) {
      if (members.length < 2) continue;
      members.sort(compareKeepScore);
      const keeper = members[0];
      const ids = members.map((item) => item.key);
      ids.forEach((key) => exactKeys.add(key));
      const basis = [];
      const dois = [...new Set(members.map((item) => item.doi).filter(Boolean))];
      const arxivs = [...new Set(members.map((item) => item.arxivId).filter(Boolean))];
      if (dois.length) basis.push(...dois.map((value) => ({ type: "exact_doi", value })));
      if (arxivs.length) basis.push(...arxivs.map((value) => ({ type: "exact_arxiv_id", value })));
      const groupId = "exact-" + ids.slice().sort().join("-");
      exactGroups.push({
        groupId, matchBasis: basis, title: keeper.title, year: keeper.year,
        keeperKey: keeper.key, members, losers: members.filter((item) => item.key !== keeper.key),
        noteCount: members.reduce((sum, item) => sum + item.userNoteCount, 0),
        pinned: members.some((item) => item.userNoteCount > 0),
        selected: true,
      });
    }
    const titleIndex = new Map();
    for (const item of items) {
      if (exactKeys.has(item.key) || !item.year || isGarbageTitle(item.title, item.authorCount > 0)) continue;
      const titleKey = normalizeTitle(item.title);
      if (!titleKey) continue;
      const key = titleKey + "\u0000" + item.year;
      if (!titleIndex.has(key)) titleIndex.set(key, []);
      titleIndex.get(key).push(item);
    }
    const reviewGroups = [];
    for (const [key, members] of titleIndex) {
      if (members.length < 2) continue;
      members.sort(compareKeepScore);
      const [title, year] = key.split("\u0000");
      reviewGroups.push({
        groupId: "review-" + members.map((item) => item.key).sort().join("-"),
        title, year, keeperKey: members[0].key, members, losers: members.slice(1),
        noteCount: members.reduce((sum, item) => sum + item.userNoteCount, 0),
        pinned: members.some((item) => item.userNoteCount > 0),
        selected: false,
      });
    }
    const noYearTitleIndex = new Map();
    for (const item of items) {
      if (exactKeys.has(item.key) || item.year || isGarbageTitle(item.title, item.authorCount > 0)) continue;
      const titleKey = normalizeTitle(item.title);
      if (titleKey.length < 20) continue;
      if (!noYearTitleIndex.has(titleKey)) noYearTitleIndex.set(titleKey, []);
      noYearTitleIndex.get(titleKey).push(item);
    }
    const noYearGroups = [];
    for (const [title, members] of noYearTitleIndex) {
      if (members.length < 2) continue;
      members.sort(compareKeepScore);
      const groupId = "no-year-" + members.map((item) => item.key).sort().join("-");
      noYearGroups.push({
        groupId,
        matchType: "同标题 + 至少一条年份缺失",
        title: members[0].title,
        year: "",
        keeperKey: members[0].key,
        members,
        losers: members.filter((item) => item.key !== members[0].key),
        noteCount: members.reduce((sum, item) => sum + item.userNoteCount, 0),
        pinned: members.some((item) => item.userNoteCount > 0),
        selected: false,
      });
    }
    const missingPdf = { A: [], B: [], C: [] };
    for (const item of items) {
      if (item.pdfCount > 0) continue;
      const hasExact = Boolean(item.doi || item.arxivId);
      const validTitleOnly = normalizeTitle(item.title).length >= 12;
      const hasAuthorOrYear = Number(item.authorCount || 0) > 0 || Boolean(item.year);
      const junk = isGarbageTitle(item.title, item.authorCount > 0);
      const bucket = hasExact ? "A" : junk || !validTitleOnly || !hasAuthorOrYear ? "C" : "B";
      missingPdf[bucket].push({ ...item, selected: bucket === "A" });
    }
    exactGroups.sort((a, b) => a.groupId.localeCompare(b.groupId));
    reviewGroups.sort((a, b) => a.groupId.localeCompare(b.groupId));
    noYearGroups.sort((a, b) => a.groupId.localeCompare(b.groupId));
    const warnings = noYearGroups.length > 500
      ? [`无年份同标题复核组共 ${noYearGroups.length} 组，数量较多；列表未截断，请分批人工复核。`]
      : [];
    return { scanned: items.length, exactGroups, reviewGroups, noYearGroups, missingPdf, warnings };
  }

  function promoteToCandidate(result, itemKey) {
    const item = result && result.missingPdf && result.missingPdf.C.find((entry) => entry.key === itemKey);
    if (!item) return false;
    item.selected = true;
    return true;
  }

  function dataProvider(row, field) {
    return row && Object.prototype.hasOwnProperty.call(row, field) ? row[field] : "";
  }

  function toMarkdown(result) {
    const lines = ["# ZotBatch 只读预检报告", "", `扫描文献条目：${result.scanned}`, `精确重复组：${result.exactGroups.length}`, `同标题年份待人工复核：${result.reviewGroups.length}`, `无年份同标题待人工复核：${result.noYearGroups.length}`, ""];
    for (const warning of result.warnings || []) lines.push(`> 警告：${warning}`, "");
    const addGroups = (heading, groups, defaultMatch) => {
      lines.push(`## ${heading}`, "");
      for (const group of groups) {
        lines.push(`### ${group.groupId}${group.pinned ? " · 含手写笔记" : ""}`, `- 匹配依据：${group.matchBasis ? group.matchBasis.map((basis) => `${basis.type}=${basis.value}`).join("; ") : group.matchType || defaultMatch}`, `- 年份：${group.year || "未识别"}`, `- 保留项：${group.keeperKey}`, `- 已勾选：${group.selected ? "是" : "否"}`);
        for (const member of group.members) lines.push(`- ${member.key === group.keeperKey ? "保留" : "并入"}：${member.key}｜${member.title}｜${member.year || "年份未识别"}｜PDF ${member.pdfCount}｜笔记 ${member.userNoteCount}`);
        lines.push("");
      }
    };
    addGroups("精确标识重复", result.exactGroups, "精确标识");
    addGroups("同标题年份（仅供人工复核）", result.reviewGroups, "同标题 + 四位年份");
    addGroups("无年份同标题（仅供人工复核）", result.noYearGroups, "同标题 + 至少一条年份缺失");
    lines.push("## 缺 PDF 清单", "");
    for (const bucket of ["A", "B", "C"]) {
      lines.push(`### ${bucket} 桶（${result.missingPdf[bucket].length}）`, "");
      for (const item of result.missingPdf[bucket]) lines.push(`- [${item.selected ? "x" : " "}] ${item.key}｜${item.title}｜${item.year || "年份未识别"}`);
      lines.push("");
    }
    lines.push("> 本报告只读扫描；勾选仅影响导出内容。未修改 Zotero 文库。", "");
    return lines.join("\n");
  }

  return { extractYear, normalizeDoi, normalizeArxiv, normalizeTitle, isGarbageTitle, buildPreflight, promoteToCandidate, dataProvider, toMarkdown };
})();
