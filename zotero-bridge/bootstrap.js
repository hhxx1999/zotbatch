/* global Services, Zotero, ZotBatchBridge */
"use strict";

var _zotbatchRootURI = null;

function install() {}

function uninstall() {}

async function startup({ rootURI, version }) {
  _zotbatchRootURI = rootURI;
  try {
    Services.scriptloader.loadSubScript(rootURI + "bridge-server.js");
    Services.scriptloader.loadSubScript(rootURI + "preflight/core.js");
    Services.scriptloader.loadSubScript(rootURI + "preflight/ui.js");
    if (typeof ZotBatchBridge !== "undefined") {
      await ZotBatchBridge.start({ version });
    }
  } catch (err) {
    // 2026-12-09 审核 C3：不让失败变成未处理 rejection —— 至少要在 Zotero 日志里说清为什么没起来
    try {
      Zotero.logError("ZotBatchBridge failed to start: " + err);
    } catch (_e) {
      Services.console.logStringMessage("ZotBatchBridge failed to start: " + err);
    }
  }
}

function onMainWindowLoad({ window }) {
  try {
    if (typeof ZotBatchPreflightUI !== "undefined") ZotBatchPreflightUI.onWindowLoad(window);
  } catch (err) {
    Zotero.logError("ZotBatchPreflight failed to attach: " + err);
  }
}

function onMainWindowUnload({ window }) {
  try {
    if (typeof ZotBatchPreflightUI !== "undefined") ZotBatchPreflightUI.onWindowUnload(window);
  } catch (_err) {
    /* the closing window owns no persistent Zotero state */
  }
}

function shutdown() {
  try {
    if (typeof ZotBatchPreflightUI !== "undefined") {
      ZotBatchPreflightUI.stop();
    }
    if (typeof ZotBatchBridge !== "undefined") {
      ZotBatchBridge.stop();
    }
  } catch (err) {
    try {
      Zotero.logError("ZotBatchBridge failed to stop cleanly: " + err);
    } catch (_e) {
      /* ignore */
    }
  }
}
