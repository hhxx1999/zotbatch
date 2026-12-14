"""Watch-folder polling and state regressions."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from zotbatch.cli import main
from zotbatch.watch import poll_once


def _rows(state: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in state.read_text(encoding="utf-8").splitlines()]


def test_watch_once_queues_only_new_pdfs() -> None:
    with tempfile.TemporaryDirectory(prefix="zotbatch-watch-test-") as directory:
        folder = Path(directory)
        state = folder / "state.jsonl"
        (folder / "first.pdf").write_bytes(b"%PDF-first")
        (folder / "ignore.txt").write_bytes(b"not a pdf")

        args = ["watch", "--dir", str(folder), "--state", str(state), "--once"]
        assert main(args) == 0
        rows = _rows(state)
        assert len(rows) == 1
        assert rows[0]["status"] == "queued"
        assert rows[0]["size"] == len(b"%PDF-first")
        assert isinstance(rows[0]["mtime"], float)
        assert len(str(rows[0]["sha256"])) == 64

        assert main(args) == 0
        assert _rows(state) == rows

        (folder / "second.PDF").write_bytes(b"%PDF-second")
        assert main(args) == 0
        assert len(_rows(state)) == 2

        (folder / "copy.pdf").write_bytes(b"%PDF-first")
        assert main(args) == 0
        assert [row["status"] for row in _rows(state)] == ["queued", "queued", "skipped"]


def test_execute_processes_existing_queue_and_retries_failure() -> None:
    with tempfile.TemporaryDirectory(prefix="zotbatch-watch-test-") as directory:
        folder = Path(directory)
        state = folder / "state.jsonl"
        pdf = folder / "one.pdf"
        pdf.write_bytes(b"%PDF-one")
        assert poll_once(folder, state) == 0

        calls: list[Path] = []

        def fail_once(path: Path) -> int:
            calls.append(path)
            return 2 if len(calls) == 1 else 0

        assert poll_once(folder, state, execute=True, run_pdf=fail_once) == 2
        assert [row["status"] for row in _rows(state)] == ["queued"]
        assert poll_once(folder, state, execute=True, run_pdf=fail_once) == 0
        assert [row["status"] for row in _rows(state)] == ["queued", "processed"]
        assert poll_once(folder, state, execute=True, run_pdf=fail_once) == 0
        assert calls == [pdf, pdf]