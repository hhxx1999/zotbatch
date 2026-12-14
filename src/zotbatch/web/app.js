"use strict";

const rows = document.getElementById("items");
const status = document.getElementById("status");
const exportButton = document.getElementById("export");
let plan;
let controls = [];

function cell(row, value) {
  const td = document.createElement("td");
  td.textContent = value || "—";
  row.appendChild(td);
  return td;
}

async function loadPlan() {
  try {
    const response = await fetch("/api/plan");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    plan = await response.json();
    controls = plan.items.map((item) => {
      const row = document.createElement("tr");
      cell(row, item.metadata.title);
      cell(row, item.metadata.year);
      cell(row, item.metadata.doi);
      const pathCell = cell(row, "");
      const path = document.createElement("input");
      path.type = "text";
      path.value = item.collection_path.join("/");
      path.setAttribute("aria-label", `目标集合：${item.metadata.title}`);
      pathCell.textContent = "";
      pathCell.appendChild(path);
      const skipCell = cell(row, "");
      const skip = document.createElement("input");
      skip.type = "checkbox";
      skip.checked = item.action === "skip_duplicate";
      skip.disabled = item.action === "skip_duplicate";
      skip.setAttribute("aria-label", `跳过：${item.metadata.title}`);
      skipCell.textContent = "";
      skipCell.appendChild(skip);
      rows.appendChild(row);
      return { path, skip };
    });
    status.textContent = `已读取 ${plan.items.length} 条。原计划中的重复项保持跳过；导出不会执行导入。`;
    exportButton.disabled = false;
  } catch (error) {
    status.textContent = `读取失败：${error.message}`;
  }
}

exportButton.addEventListener("click", async () => {
  const reviewed = structuredClone(plan);
  reviewed.items.forEach((item, index) => {
    const { path, skip } = controls[index];
    item.collection_path = path.value.trim()
      ? path.value.split("/").map((part) => part.trim())
      : [];
    if (skip.checked && item.action !== "skip_duplicate") {
      item.action = "skip_duplicate";
      item.reason = "Skipped in local review";
    }
  });
  exportButton.disabled = true;
  try {
    const response = await fetch("/api/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reviewed),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
    status.textContent = `已导出：${result.path}。请核对后运行 zotbatch import。`;
  } catch (error) {
    status.textContent = `导出失败：${error.message}`;
    exportButton.disabled = false;
  }
});

loadPlan();
