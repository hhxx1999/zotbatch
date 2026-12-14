"""Polling watch folder with an append-only JSONL state file."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from zotbatch.scanner import compute_sha256, iter_pdf_files


def _load_state(state: Path) -> list[dict[str, object]]:
    if not state.exists():
        return []
    rows: list[dict[str, object]] = []
    with state.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("sha256"), str) or row.get("status") not in {"queued", "processed", "skipped"}:
                raise ValueError(f"Invalid watch state at {state}:{number}")
            rows.append(row)
    return rows


def _append(state: Path, row: dict[str, object]) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def poll_once(
    folder: Path,
    state: Path,
    *,
    execute: bool = False,
    run_pdf: Callable[[Path], int] | None = None,
) -> int:
    """Record unseen PDFs; optionally pass queued PDFs to the existing run command."""
    if not folder.is_dir():
        raise NotADirectoryError(f"Watch directory does not exist: {folder}")
    rows = _load_state(state)
    latest = {str(row["path"]): row for row in rows if isinstance(row.get("path"), str)}
    seen_hashes = {str(row["sha256"]) for row in rows}
    result = 0
    for pdf in iter_pdf_files(folder):
        path = str(pdf.resolve())
        before = pdf.stat()
        sha256 = compute_sha256(pdf)
        after = pdf.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            continue  # Still being copied; retry on the next poll.
        current = latest.get(path)
        if current is not None and current["sha256"] == sha256:
            if current["status"] != "queued" or not execute:
                continue
            row = current
        else:
            row = {
                "path": path,
                "sha256": sha256,
                "size": after.st_size,
                "mtime": after.st_mtime,
                "status": "skipped" if sha256 in seen_hashes else "queued",
            }
            _append(state, row)
            latest[path] = row
            seen_hashes.add(sha256)
        if execute and row["status"] == "queued":
            if run_pdf is None:
                raise ValueError("run_pdf is required when execute is enabled")
            run_result = run_pdf(pdf)
            if run_result == 0:
                processed = {**row, "status": "processed"}
                _append(state, processed)
                latest[path] = processed
            else:
                result = run_result
    return result