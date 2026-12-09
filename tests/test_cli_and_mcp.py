"""End-to-end CLI and stdio MCP server tests."""

from __future__ import annotations

import io
import json
from pathlib import Path

from zotbatch.cli import main
from zotbatch.mcp_server import handle_rpc_message, serve_stdio


def test_cli_run_dry_run_and_execute_bibtex(sample_pdf_corpus: Path, tmp_path: Path, capsys) -> None:
    work_dir = tmp_path / "work"

    # Dry-run with scanned PDF -> returns exit code 2 (needs_review present)
    rc = main(
        [
            "run",
            str(sample_pdf_corpus),
            "--offline",
            "--no-zotero-check",
            "--work-dir",
            str(work_dir),
            "--json",
        ]
    )
    assert rc == 2
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["dry_run"] is True
    assert dry_payload["summary"]["dry_run"] == 2
    assert dry_payload["summary"]["needs_review"] == 1

    # Execute with --include-review and --backend bibtex -> exit code 0
    rc_exec = main(
        [
            "run",
            str(sample_pdf_corpus),
            "--execute",
            "--offline",
            "--no-zotero-check",
            "--include-review",
            "--backend",
            "bibtex",
            "--work-dir",
            str(work_dir),
            "--json",
        ]
    )
    assert rc_exec == 0
    exec_payload = json.loads(capsys.readouterr().out)
    assert exec_payload["dry_run"] is False
    assert exec_payload["summary"]["created"] == 3
    assert Path(exec_payload["artifacts"]["bibtex"]).is_file()
    assert Path(exec_payload["artifacts"]["report_markdown"]).is_file()

    # Render CSV report from saved report JSON
    csv_out = tmp_path / "audit.csv"
    rc_rep = main(["report", exec_payload["artifacts"]["report_json"], "--format", "csv", "-o", str(csv_out)])
    assert rc_rep == 0
    assert "zotero_item_key" in csv_out.read_text(encoding="utf-8")


def test_mcp_stdio_round_trip_newline_and_framed(sample_pdf_corpus: Path) -> None:
    # Direct RPC checks
    init_resp = handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "zotbatch"

    tools_resp = handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools_resp is not None
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"zotbatch_status", "zotbatch_scan", "zotbatch_plan", "zotbatch_import", "zotbatch_rollback"} <= tool_names

    # Full stdio loop test (newline-delimited JSON-RPC)
    requests = [
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "zotbatch_scan", "arguments": {"path": str(sample_pdf_corpus)}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "zotbatch_plan", "arguments": {"path": str(sample_pdf_corpus), "offline": True, "mode": "linked"}},
        },
    ]
    raw_in = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
    in_buf = io.BytesIO(raw_in)
    out_buf = io.BytesIO()
    assert serve_stdio(stdin=in_buf, stdout=out_buf) == 0

    lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    scan_result = json.loads(lines[0]["result"]["content"][0]["text"])
    assert scan_result["count"] == 4
    plan_result = json.loads(lines[1]["result"]["content"][0]["text"])
    assert plan_result["attachment_mode"] == "linked"
    assert plan_result["summary"]["create"] == 2
