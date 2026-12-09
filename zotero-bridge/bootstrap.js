/* global Services, Zotero, ZotBatchBridge */
"use strict";

var _zotbatchRootURI = null;

function install() {}

function uninstall() {}

async function startup({ rootURI }) {
  _zotbatchRootURI = rootURI;
  try {
    Services.scriptloader.loadSubScript(rootURI + "bridge-server.js");
    if (typeof ZotBatchBridge !== "undefined") {
      await ZotBatchBridge.start();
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

function shutdown() {
  try {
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
