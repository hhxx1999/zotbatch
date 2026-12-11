/* global Zotero, ZotBatchPreflightCore */
"use strict";

var ZotBatchPreflightUI = (function () {
  let mainWindow = null;
  let toolbarItem = null;
  let panel = null;
  let model = null;
  let rootClick = null;
  let rootChange = null;
  let styleElement = null;
  const XHTML_NS = "http://www.w3.org/1999/xhtml";

  function htmlElement(doc, tag) {
    return doc.createElementNS ? doc.createElementNS(XHTML_NS, tag) : doc.createElement(tag);
  }

  function textElement(doc, tag, text, className) {
    const el = htmlElement(doc, tag);
    if (text !== undefined) el.textContent = String(text);
    if (className) el.className = className;
    return el;
  }

  function getField(item, name) {
    try { return item.getField(name) || ""; } catch (_err) { return ""; }
  }

  function isTopLevel(item) {
    if (typeof item.isAttachment === "function" && item.isAttachment()) return false;
    if (typeof item.isNote === "function" && item.isNote()) return false;
    if (item.itemType === "annotation") return false;
    if (typeof item.isRegularItem === "function" && !item.isRegularItem()) return false;
    if (typeof item.isTopLevelItem === "function") return item.isTopLevelItem();
    return !item.parentID;
  }

  function userNoteText(note) {
    try { return String(note.getNote ? note.getNote() : ""); } catch (_err) { return ""; }
  }

  async function readLibrary() {
    const pane = mainWindow && mainWindow.ZoteroPane;
    const libraryID = pane && typeof pane.getSelectedLibraryID === "function"
      ? pane.getSelectedLibraryID()
      : Zotero.Libraries.userLibraryID;
    const idsOrItems = await Zotero.Items.getAll(libraryID);
    const allItems = idsOrItems.length && typeof idsOrItems[0] === "number"
      ? await Zotero.Items.getAsync(idsOrItems)
      : idsOrItems;
    const byId = new Map(allItems.map((item) => [item.id, item]));
    const children = new Map();
    for (const item of allItems) {
      if (!item.parentID) continue;
      if (!children.has(item.parentID)) children.set(item.parentID, []);
      children.get(item.parentID).push(item);
    }
    const records = [];
    for (const item of allItems) {
      if (!isTopLevel(item)) continue;
      const itemChildren = children.get(item.id) || [];
      const attachmentChildren = itemChildren.filter((child) => typeof child.isAttachment === "function" && child.isAttachment());
      const pdfAttachments = attachmentChildren.filter((attachment) => {
        const contentType = attachment.attachmentContentType || getField(attachment, "contentType");
        const title = getField(attachment, "title");
        return String(contentType).toLowerCase() === "application/pdf" || /\.pdf$/i.test(String(title));
      });
      const nestedAttachmentChildren = attachmentChildren.flatMap((attachment) => children.get(attachment.id) || []);
      const notes = itemChildren.concat(nestedAttachmentChildren).filter((child) => typeof child.isNote === "function" && child.isNote());
      const userNotes = notes.filter((note) => !/data-zotbatch-quickpeek\s*=\s*["']1["']/i.test(userNoteText(note)));
      const annotations = nestedAttachmentChildren.filter((child) => getField(child, "itemType") === "annotation" || child.itemType === "annotation");
      const creators = typeof item.getCreators === "function" ? item.getCreators() : [];
      const doi = getField(item, "DOI");
      const extra = getField(item, "extra");
      const url = getField(item, "url");
      const date = getField(item, "date");
      const title = getField(item, "title");
      const abstract = getField(item, "abstractNote");
      records.push({
        key: item.key,
        title,
        date,
        doi: [doi, extra, url].filter(Boolean).join("\n"),
        arxiv: [extra, url].filter(Boolean).join("\n"),
        authorCount: creators.length,
        collectionCount: typeof item.getCollections === "function" ? item.getCollections().length : 0,
        userNoteCount: userNotes.length,
        annotationCount: annotations.length,
        pdfCount: pdfAttachments.length,
        dateAdded: item.dateAdded || getField(item, "dateAdded"),
        metadataScore: [title, doi, date, creators.length, getField(item, "publicationTitle"), abstract].filter(Boolean).length,
      });
    }
    return records;
  }

  function makeButton(doc, label, action, className) {
    const button = textElement(doc, "button", label, className || "zbp-button");
    button.type = "button";
    button.dataset.action = action;
    return button;
  }

  function appendRow(doc, parent, label, checked, dataset, checkedLabel) {
    const row = textElement(doc, "label", undefined, "zbp-row");
    const box = htmlElement(doc, "input");
    box.type = "checkbox";
    box.checked = Boolean(checked);
    for (const [key, value] of Object.entries(dataset)) box.dataset[key] = String(value);
    row.appendChild(box);
    row.appendChild(textElement(doc, "span", label));
    if (checkedLabel) row.appendChild(textElement(doc, "small", checkedLabel, "zbp-muted"));
    parent.appendChild(row);
    return row;
  }

  function renderGroup(doc, parent, group, titleReview) {
    const card = textElement(doc, "section", undefined, "zbp-card" + (group.pinned ? " zbp-pinned" : ""));
    card.dataset.groupId = group.groupId;
    const heading = textElement(doc, "div", undefined, "zbp-heading");
    const title = textElement(doc, "strong", `${group.title}${group.year ? ` (${group.year})` : ""}`);
    heading.appendChild(title);
    if (group.pinned) heading.appendChild(textElement(doc, "span", `含手写笔记 ${group.noteCount}`, "zbp-note-badge"));
    card.appendChild(heading);
    appendRow(doc, card, "纳入导出报告", group.selected, { role: "group-select", groupId: group.groupId });
    const keep = textElement(doc, "label", "建议保留项：", "zbp-keep");
    const select = htmlElement(doc, "select");
    select.dataset.role = "keeper";
    select.dataset.groupId = group.groupId;
    for (const item of group.members) {
      const option = htmlElement(doc, "option");
      option.value = item.key;
      option.textContent = `${item.key} · ${item.title}`;
      option.selected = item.key === group.keeperKey;
      select.appendChild(option);
    }
    keep.appendChild(select);
    card.appendChild(keep);
    if (titleReview) card.appendChild(textElement(doc, "p", `${group.matchType || "仅按同标题和四位年份"}；默认不勾选，请人工判断是否为重复。`, "zbp-warning"));
    const list = textElement(doc, "ul", undefined, "zbp-members");
    for (const item of group.members) {
      const li = textElement(doc, "li", `${item.key} · ${item.title} · ${item.year || "年份未识别"} · PDF ${item.pdfCount} · 笔记 ${item.userNoteCount}`);
      li.dataset.key = item.key;
      if (item.key === group.keeperKey) li.className = "zbp-retain";
      list.appendChild(li);
    }
    card.appendChild(list);
    parent.appendChild(card);
  }

  function renderMissingBucket(doc, parent, bucket, items, collapsed) {
    const details = htmlElement(doc, "details");
    details.open = !collapsed;
    const summary = textElement(doc, "summary", `${bucket} 桶 · ${items.length} 条${collapsed ? "（默认折叠）" : ""}`);
    details.appendChild(summary);
    const list = textElement(doc, "div", undefined, "zbp-list");
    for (const item of items) {
      const row = htmlElement(doc, "div");
      row.className = "zbp-pdf-row";
      appendRow(doc, row, `${item.key} · ${item.title} · ${item.year || "年份未识别"}`, item.selected, { role: "pdf-select", key: item.key }, bucket === "A" ? "有 DOI/arXiv" : bucket === "B" ? "仅标题候选" : "疑似垃圾");
      if (bucket === "C") {
        const promote = makeButton(doc, "改为候选", "promote-pdf");
        promote.dataset.key = item.key;
        row.appendChild(promote);
      }
      list.appendChild(row);
    }
    details.appendChild(list);
    parent.appendChild(details);
  }

  function render() {
    const doc = mainWindow.document;
    panel.textContent = "";
    const shell = textElement(doc, "div", undefined, "zbp-shell");
    const header = textElement(doc, "header", undefined, "zbp-header");
    header.appendChild(textElement(doc, "div", "ZotBatch · 只读预检", "zbp-title"));
    header.appendChild(textElement(doc, "p", "扫描仅读取当前个人文库；勾选和保留项选择仅用于报告，不执行合并、补齐或写库。", "zbp-muted"));
    header.appendChild(makeButton(doc, "关闭", "close", "zbp-close"));
    shell.appendChild(header);
    if (!model) {
      shell.appendChild(textElement(doc, "p", "点击“扫描当前文库”生成预检报告。"));
      shell.appendChild(makeButton(doc, "扫描当前文库", "scan"));
    } else {
      const summary = textElement(doc, "div", `文献 ${model.scanned} 条 · 精确重复 ${model.exactGroups.length} 组 · 同标题年份待复核 ${model.reviewGroups.length} 组 · 无年份或跨年份同标题 ${model.noYearGroups.length} 组 · 缺 PDF ${model.missingPdf.A.length + model.missingPdf.B.length + model.missingPdf.C.length} 条`, "zbp-summary");
      shell.appendChild(summary);
      for (const warning of model.warnings || []) shell.appendChild(textElement(doc, "p", warning, "zbp-warning"));
      const pinned = model.exactGroups.filter((group) => group.pinned).concat(model.reviewGroups.filter((group) => group.pinned), model.noYearGroups.filter((group) => group.pinned));
      if (pinned.length) {
        shell.appendChild(textElement(doc, "h2", `含手写笔记 · ${pinned.length} 组优先复核`));
        const list = textElement(doc, "div", undefined, "zbp-list");
        for (const group of pinned) renderGroup(doc, list, group, model.reviewGroups.includes(group) || model.noYearGroups.includes(group));
        shell.appendChild(list);
      }
      shell.appendChild(textElement(doc, "h2", "DOI / arXiv 精确重复"));
      const exact = textElement(doc, "div", undefined, "zbp-list");
      for (const group of model.exactGroups) if (!group.pinned) renderGroup(doc, exact, group, false);
      shell.appendChild(exact);
      shell.appendChild(textElement(doc, "h2", "同标题 + 年份 · 需人工复核"));
      const review = textElement(doc, "div", undefined, "zbp-list");
      for (const group of model.reviewGroups) if (!group.pinned) renderGroup(doc, review, group, true);
      shell.appendChild(review);
      shell.appendChild(textElement(doc, "h2", "无年份或跨年份同标题 · 需人工复核"));
      const noYear = textElement(doc, "div", undefined, "zbp-list");
      for (const group of model.noYearGroups) if (!group.pinned) renderGroup(doc, noYear, group, true);
      shell.appendChild(noYear);
      shell.appendChild(textElement(doc, "h2", "缺 PDF"));
      renderMissingBucket(doc, shell, "A", model.missingPdf.A, false);
      renderMissingBucket(doc, shell, "B", model.missingPdf.B, false);
      renderMissingBucket(doc, shell, "C", model.missingPdf.C, true);
      const footer = textElement(doc, "footer", undefined, "zbp-footer");
      footer.appendChild(makeButton(doc, "重新扫描", "scan"));
      footer.appendChild(makeButton(doc, "导出 Markdown", "export", "zbp-primary"));
      shell.appendChild(footer);
    }
    panel.appendChild(shell);
  }

  function installStyles(doc) {
    if (doc.getElementById("zotbatch-preflight-style")) return;
    const style = htmlElement(doc, "style");
    style.id = "zotbatch-preflight-style";
    style.textContent = `#zotbatch-preflight{position:fixed;inset:4vh 4vw;z-index:2147483000;background:#f7f9fc;color:#172033;border:1px solid #aeb9ca;border-radius:10px;box-shadow:0 12px 40px #0005;font:14px/1.45 sans-serif;overflow:auto}#zotbatch-preflight .zbp-shell{padding:18px;max-width:1100px;margin:auto}#zotbatch-preflight .zbp-header{position:relative;border-bottom:1px solid #d8deea;padding-bottom:12px}#zotbatch-preflight .zbp-title{font-size:22px;font-weight:700}#zotbatch-preflight .zbp-muted{color:#637087}#zotbatch-preflight .zbp-close{position:absolute;right:0;top:0}#zotbatch-preflight h2{font-size:17px;margin:20px 0 8px}#zotbatch-preflight .zbp-summary{margin:12px 0;padding:10px;background:#eaf1fb;border-radius:6px}#zotbatch-preflight .zbp-list{display:grid;gap:8px}#zotbatch-preflight .zbp-card{border:1px solid #d5ddea;border-radius:7px;padding:10px;background:white}#zotbatch-preflight .zbp-pinned{border:2px solid #e0a93d;background:#fffaf0}#zotbatch-preflight .zbp-heading{display:flex;gap:12px;align-items:center;margin-bottom:8px}#zotbatch-preflight .zbp-note-badge{color:#754b00;background:#ffedb5;padding:2px 7px;border-radius:10px}#zotbatch-preflight .zbp-row{display:flex;align-items:center;gap:8px;margin:5px 0}#zotbatch-preflight .zbp-row small{margin-left:auto}#zotbatch-preflight .zbp-keep{display:flex;gap:8px;align-items:center;margin:7px 0}#zotbatch-preflight select{max-width:80%;padding:4px}#zotbatch-preflight .zbp-members{margin:6px 0 0;padding-left:22px}#zotbatch-preflight .zbp-retain{font-weight:700}#zotbatch-preflight .zbp-warning{color:#885500}#zotbatch-preflight details{border:1px solid #d5ddea;border-radius:6px;padding:8px;margin:7px 0;background:white}#zotbatch-preflight summary{cursor:pointer;font-weight:700}#zotbatch-preflight button{padding:7px 12px;margin-right:8px;border:1px solid #9aa8bc;border-radius:5px;background:white;cursor:pointer}#zotbatch-preflight .zbp-primary{background:#2463c7;color:white;border-color:#2463c7}#zotbatch-preflight .zbp-footer{position:sticky;bottom:0;background:#f7f9fc;padding:12px 0}`;
    doc.documentElement.appendChild(style);
    styleElement = style;
  }

  function installPanel(win) {
    mainWindow = win;
    const doc = win.document;
    installStyles(doc);
    panel = doc.getElementById("zotbatch-preflight");
    if (panel) return;
    panel = htmlElement(doc, "div");
    panel.id = "zotbatch-preflight";
    panel.hidden = true;
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "ZotBatch 只读预检");
    panel.addEventListener("click", onRootClick);
    panel.addEventListener("change", onRootChange);
    rootClick = onRootClick;
    rootChange = onRootChange;
    doc.documentElement.appendChild(panel);
  }

  function openPanel() {
    if (!mainWindow || mainWindow.closed) return;
    installPanel(mainWindow);
    panel.hidden = false;
    render();
  }

  async function scan() {
    const shell = textElement(mainWindow.document, "p", "正在读取内存索引…");
    panel.textContent = "";
    panel.appendChild(shell);
    const records = await readLibrary();
    model = ZotBatchPreflightCore.buildPreflight(records);
    render();
  }

  function onRootClick(event) {
    const button = event.target.closest && event.target.closest("[data-action]");
    if (!button || !panel.contains(button)) return;
    if (button.dataset.action === "close") panel.hidden = true;
    if (button.dataset.action === "promote-pdf" && model) {
      const promoted = ZotBatchPreflightCore.promoteToCandidate(model, button.dataset.key);
      if (promoted) {
        const row = button.closest(".zbp-pdf-row");
        const checkbox = row && row.querySelector('input[type="checkbox"]');
        if (checkbox) checkbox.checked = true;
        button.textContent = "已改为候选";
        button.disabled = true;
      }
      return;
    }
    if (button.dataset.action === "scan") scan().catch((err) => {
      panel.textContent = "";
      panel.appendChild(textElement(mainWindow.document, "p", `扫描失败：${err.message || err}`));
      panel.appendChild(makeButton(mainWindow.document, "关闭", "close"));
    });
    if (button.dataset.action === "export" && model) {
      const markdown = ZotBatchPreflightCore.toMarkdown(model);
      const blob = new mainWindow.Blob([markdown], { type: "text/markdown;charset=utf-8" });
      const url = mainWindow.URL.createObjectURL(blob);
      const link = textElement(mainWindow.document, "a", "下载报告");
      link.href = url;
      link.download = "zotbatch-readonly-preflight.md";
      panel.appendChild(link);
      link.click();
      link.remove();
      mainWindow.setTimeout(() => mainWindow.URL.revokeObjectURL(url), 0);
    }
  }

  function onRootChange(event) {
    if (!model) return;
    const control = event.target;
    const role = control.dataset && control.dataset.role;
    if (role === "group-select") {
      const group = [...model.exactGroups, ...model.reviewGroups, ...model.noYearGroups].find((entry) => entry.groupId === control.dataset.groupId);
      if (group) group.selected = control.checked;
    } else if (role === "pdf-select") {
      for (const bucket of Object.values(model.missingPdf)) {
        const item = bucket.find((entry) => entry.key === control.dataset.key);
        if (item) item.selected = control.checked;
      }
    } else if (role === "keeper") {
      const group = model.exactGroups.find((entry) => entry.groupId === control.dataset.groupId);
      const reviewGroup = model.reviewGroups.find((entry) => entry.groupId === control.dataset.groupId);
      const noYearGroup = model.noYearGroups.find((entry) => entry.groupId === control.dataset.groupId);
      if (group) group.keeperKey = control.value;
      if (reviewGroup) reviewGroup.keeperKey = control.value;
      if (noYearGroup) noYearGroup.keeperKey = control.value;
      const card = control.closest(".zbp-card");
      if (card) {
        for (const row of card.querySelectorAll(".zbp-members li")) {
          row.classList.toggle("zbp-retain", row.dataset.key === control.value);
        }
      }
    }
  }

  function attachMenu(win) {
    if (!win || !win.document) return;
    mainWindow = win;
    const doc = win.document;
    const menu = doc.getElementById("menu_ToolsPopup");
    if (doc.getElementById("zotbatch-preflight-menuitem")) return;
    const toolbar = doc.getElementById("zotero-toolbar") || doc.getElementById("zotero-items-toolbar");
    const parent = menu || toolbar;
    if (!parent) return;
    const elementName = menu ? "menuitem" : "toolbarbutton";
    const item = doc.createXULElement ? doc.createXULElement(elementName) : doc.createElement(elementName);
    item.id = "zotbatch-preflight-menuitem";
    item.setAttribute(menu ? "label" : "tooltiptext", "ZotBatch：只读预检面板");
    if (!menu) item.setAttribute("label", "ZotBatch 预检");
    item.addEventListener("command", openPanel);
    parent.appendChild(item);
    toolbarItem = item;
  }

  return {
    start() {},
    onWindowLoad(win) {
      mainWindow = win;
      attachMenu(win);
    },
    onWindowUnload(win) {
      if (toolbarItem && toolbarItem.parentNode) toolbarItem.parentNode.removeChild(toolbarItem);
      toolbarItem = null;
      if (panel) {
        panel.removeEventListener("click", rootClick);
        panel.removeEventListener("change", rootChange);
        if (panel.parentNode) panel.parentNode.removeChild(panel);
      }
      if (styleElement && styleElement.parentNode) styleElement.parentNode.removeChild(styleElement);
      panel = null;
      styleElement = null;
      model = null;
      if (mainWindow === win) mainWindow = null;
    },
    stop() {
      if (mainWindow) this.onWindowUnload(mainWindow);
    },
    _internals: { buildPreflight: (...args) => ZotBatchPreflightCore.buildPreflight(...args), readLibrary },
  };
})();
