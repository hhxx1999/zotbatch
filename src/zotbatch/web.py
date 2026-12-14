"""Loopback-only review page for an existing zotbatch import plan."""

from __future__ import annotations

import contextlib
import copy
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast

from zotbatch.models import ImportPlan

_ASSETS = Path(__file__).with_suffix("")
_SKIP_REASON = "Skipped in local review"
_MAX_BODY = 8 * 1024 * 1024


def read_plan(path: Path) -> dict[str, Any]:
    """Read a plan before serving; reject unrelated or malformed JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("Plan must be a JSON object with an items list")
    ImportPlan.from_dict(data)
    return data


def reviewed_path(path: Path) -> Path:
    return path.with_name(f"{path.stem}.reviewed.json")


def review_plan(source: dict[str, Any], submitted: Any) -> dict[str, Any]:
    """Accept only collection and skip edits; retain the source's import contract."""
    if not isinstance(submitted, dict) or set(submitted) != set(source):
        raise ValueError("Submitted plan structure differs from the source")
    source_items = source["items"]
    submitted_items = submitted.get("items")
    if not isinstance(submitted_items, list) or len(submitted_items) != len(source_items):
        raise ValueError("Submitted items differ from the source")

    result = copy.deepcopy(source)
    for original, edited, output in zip(source_items, submitted_items, result["items"], strict=True):
        if not isinstance(original, dict) or not isinstance(edited, dict):
            raise ValueError("Each plan item must be an object")
        path = edited.get("collection_path")
        if not isinstance(path, list) or any(
            not isinstance(part, str) or not part.strip() or "/" in part or "\\" in part
            for part in path
        ):
            raise ValueError("Collection path must be a list of nonempty names")
        action = edited.get("action")
        if action not in (original["action"], "skip_duplicate"):
            raise ValueError("Only skipping an item is allowed")
        output["collection_path"] = path
        if action == "skip_duplicate" and original["action"] != "skip_duplicate":
            output["action"] = "skip_duplicate"
            output["reason"] = _SKIP_REASON
        if edited != output:
            raise ValueError("Submitted plan changes protected item fields")

    result["summary"] = ImportPlan.from_dict(result).summary()
    expected_top = dict(result)
    expected_top["summary"] = submitted.get("summary")
    if submitted != expected_top:
        raise ValueError("Submitted plan changes protected fields")
    return result


def save_reviewed_plan(path: Path, source: dict[str, Any], submitted: Any) -> Path:
    result = review_plan(source, submitted)
    output = reviewed_path(path)
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return output


def make_server(plan_path: Path, *, host: str = "127.0.0.1", port: int = 0) -> HTTPServer:
    if host != "127.0.0.1":
        raise ValueError("Web review is restricted to --host 127.0.0.1")
    if not 0 <= port <= 65535:
        raise ValueError("Port must be between 0 and 65535")
    source = read_plan(plan_path)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: HTTPStatus, payload: object) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _drain_body(self, length: int) -> None:
            while length:
                chunk = self.rfile.read(min(length, 64 * 1024))
                if not chunk:
                    break
                length -= len(chunk)

        def _valid_host(self, body_length: int | None = None) -> bool:
            expected = f"127.0.0.1:{cast(HTTPServer, self.server).server_port}"
            if self.headers.get("Host") != expected:
                if body_length is not None:
                    self._drain_body(body_length)
                self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid Host header"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._valid_host():
                return
            if self.path == "/api/plan":
                self._json(HTTPStatus.OK, source)
                return
            assets = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8"),
            }
            asset = assets.get(self.path)
            if asset is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            filename, content_type = asset
            asset_path = _ASSETS / filename
            body = asset_path.read_bytes() if asset_path.is_file() else _ASSET_FALLBACK[filename].encode("utf-8")
            self._send(HTTPStatus.OK, body, content_type)

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if length < 0 or length > _MAX_BODY:
                self.close_connection = True
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Invalid body length"})
                return
            if not self._valid_host(length):
                return
            if self.path != "/api/plan":
                self._drain_body(length)
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            origin = self.headers.get("Origin")
            if origin != f"http://127.0.0.1:{cast(HTTPServer, self.server).server_port}":
                self._drain_body(length)
                self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid Origin header"})
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                self._drain_body(length)
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Expected application/json"})
                return
            try:
                submitted = json.loads(self.rfile.read(length).decode("utf-8"))
                output = save_reviewed_plan(plan_path, source, submitted)
            except (UnicodeError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except FileExistsError:
                self._json(HTTPStatus.CONFLICT, {"error": "Reviewed plan already exists"})
                return
            self._json(HTTPStatus.CREATED, {"path": str(output.resolve())})

    return HTTPServer((host, port), Handler)


def serve(plan_path: Path, *, host: str = "127.0.0.1", port: int = 0) -> None:
    with make_server(plan_path, host=host, port=port) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()


# Keep bundled assets available in wheels that exclude non-Python package data.
_ASSET_FALLBACK: dict[str, str] = {
    'index.html': '<!doctype html>\n<html lang="zh-CN">\n<head>\n  <meta charset="utf-8">\n  <meta name="viewport" content="width=device-width, initial-scale=1">\n  <title>ZotBatch · 审阅导入计划</title>\n  <link rel="stylesheet" href="/style.css">\n  <script src="/app.js" defer></script>\n</head>\n<body>\n  <main>\n    <header>\n      <div>\n        <h1>审阅导入计划</h1>\n        <p>核对目标集合和跳过项，再导出供 <code>zotbatch import</code> 使用的计划。</p>\n      </div>\n      <button id="export" type="button" disabled>导出 plan.reviewed.json</button>\n    </header>\n    <p id="status" role="status">正在读取计划…</p>\n    <div class="table-wrap">\n      <table>\n        <thead><tr><th>标题</th><th>年份</th><th>DOI</th><th>目标集合</th><th>是否跳过</th></tr></thead>\n        <tbody id="items"></tbody>\n      </table>\n    </div>\n  </main>\n</body>\n</html>\n',
    'app.js': '"use strict";\n\nconst rows = document.getElementById("items");\nconst status = document.getElementById("status");\nconst exportButton = document.getElementById("export");\nlet plan;\nlet controls = [];\n\nfunction cell(row, value) {\n  const td = document.createElement("td");\n  td.textContent = value || "—";\n  row.appendChild(td);\n  return td;\n}\n\nasync function loadPlan() {\n  try {\n    const response = await fetch("/api/plan");\n    if (!response.ok) throw new Error(`HTTP ${response.status}`);\n    plan = await response.json();\n    controls = plan.items.map((item) => {\n      const row = document.createElement("tr");\n      cell(row, item.metadata.title);\n      cell(row, item.metadata.year);\n      cell(row, item.metadata.doi);\n      const pathCell = cell(row, "");\n      const path = document.createElement("input");\n      path.type = "text";\n      path.value = item.collection_path.join("/");\n      path.setAttribute("aria-label", `目标集合：${item.metadata.title}`);\n      pathCell.textContent = "";\n      pathCell.appendChild(path);\n      const skipCell = cell(row, "");\n      const skip = document.createElement("input");\n      skip.type = "checkbox";\n      skip.checked = item.action === "skip_duplicate";\n      skip.disabled = item.action === "skip_duplicate";\n      skip.setAttribute("aria-label", `跳过：${item.metadata.title}`);\n      skipCell.textContent = "";\n      skipCell.appendChild(skip);\n      rows.appendChild(row);\n      return { path, skip };\n    });\n    status.textContent = `已读取 ${plan.items.length} 条。原计划中的重复项保持跳过；导出不会执行导入。`;\n    exportButton.disabled = false;\n  } catch (error) {\n    status.textContent = `读取失败：${error.message}`;\n  }\n}\n\nexportButton.addEventListener("click", async () => {\n  const reviewed = structuredClone(plan);\n  reviewed.items.forEach((item, index) => {\n    const { path, skip } = controls[index];\n    item.collection_path = path.value.trim()\n      ? path.value.split("/").map((part) => part.trim())\n      : [];\n    if (skip.checked && item.action !== "skip_duplicate") {\n      item.action = "skip_duplicate";\n      item.reason = "Skipped in local review";\n    }\n  });\n  exportButton.disabled = true;\n  try {\n    const response = await fetch("/api/plan", {\n      method: "POST",\n      headers: { "Content-Type": "application/json" },\n      body: JSON.stringify(reviewed),\n    });\n    const result = await response.json();\n    if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);\n    status.textContent = `已导出：${result.path}。请核对后运行 zotbatch import。`;\n  } catch (error) {\n    status.textContent = `导出失败：${error.message}`;\n    exportButton.disabled = false;\n  }\n});\n\nloadPlan();\n',
    'style.css': ':root { font-family: system-ui, sans-serif; color: #182331; background: #f5f7fa; }\nbody { margin: 0; }\nmain { max-width: 1200px; margin: 2rem auto; padding: 0 1rem; }\nheader { display: flex; align-items: center; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }\nh1 { margin-bottom: .25rem; }\np { line-height: 1.5; }\nbutton { padding: .7rem 1rem; border: 0; border-radius: .4rem; background: #175ba3; color: white; cursor: pointer; }\nbutton:disabled { opacity: .55; cursor: default; }\n.table-wrap { overflow-x: auto; background: white; border: 1px solid #d9e0e8; border-radius: .5rem; }\ntable { width: 100%; border-collapse: collapse; }\nth, td { padding: .75rem; border-bottom: 1px solid #e5eaf0; text-align: left; vertical-align: middle; }\nth { white-space: nowrap; background: #edf2f8; }\ntd:first-child { min-width: 16rem; }\ninput[type="text"] { box-sizing: border-box; width: 100%; min-width: 12rem; padding: .5rem; border: 1px solid #aab8c8; border-radius: .3rem; }\ninput[type="checkbox"] { width: 1.1rem; height: 1.1rem; }\n#status { min-height: 1.5rem; }\n',
}
