"""Pure-Python stdio MCP (Model Context Protocol) server for zotbatch.

Implements JSON-RPC 2.0 over stdio with zero extra dependencies, exposing:
- zotbatch_status: Check Zotero Local API, Connector, and Bridge reachability
- zotbatch_scan: Recursively scan a folder of PDFs and extract identifiers
- zotbatch_plan: End-to-end dry-run (scan + resolve + dedup plan)
- zotbatch_import: Execute an ImportPlan via bridge, connector, or bibtex backend
- zotbatch_rollback: Roll back a previously imported batch via the Bridge plugin
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from zotbatch import __version__
from zotbatch.importers.bibtex import BibtexImporter
from zotbatch.importers.bridge import BridgeImporter
from zotbatch.importers.connector import ConnectorImporter
from zotbatch.models import AttachmentMode, ImportPlan
from zotbatch.planner import build_import_plan
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.reporter import write_json
from zotbatch.scanner import scan_directory
from zotbatch.zotero_local import ZoteroLocalClient

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "zotbatch_status",
        "description": "Check whether Zotero desktop Local API (23119), Connector, and ZotBatch Bridge plugin (23120) are reachable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zotero_url": {"type": "string", "description": "Optional Zotero local URL (default http://127.0.0.1:23119)"},
                "bridge_url": {"type": "string", "description": "Optional Bridge URL (default http://127.0.0.1:23120)"},
            },
        },
    },
    {
        "name": "zotbatch_scan",
        "description": "Recursively scan a directory of PDFs, compute SHA-256 fingerprints, extract text/identifiers, and map folders to Zotero collection paths.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Absolute path to PDF file or directory"},
                "root_collection": {"type": "string", "description": "Optional top-level Zotero collection prefix"},
                "recursive": {"type": "boolean", "default": True},
                "preserve_folders": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "zotbatch_plan",
        "description": "Run a full dry-run pipeline (scan -> multi-source resolve -> deduplicate against Zotero) and optionally save plan JSON.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Absolute path to PDF file or directory"},
                "mode": {"type": "string", "enum": ["stored", "linked"], "default": "stored"},
                "root_collection": {"type": "string"},
                "offline": {"type": "boolean", "default": False, "description": "Disable online CrossRef/OpenAlex/arXiv lookups"},
                "enable_llm": {"type": "boolean", "default": False, "description": "Enable opt-in LLM fallback for low-confidence PDFs"},
                "min_confidence": {"type": "number", "default": 0.40},
                "output_plan_path": {"type": "string", "description": "Optional file path to persist import-plan.json"},
            },
        },
    },
    {
        "name": "zotbatch_import",
        "description": "Execute a previously generated ImportPlan JSON using bridge, connector, or bibtex backend. Defaults to dry_run=true for safety.",
        "inputSchema": {
            "type": "object",
            "required": ["plan_path"],
            "properties": {
                "plan_path": {"type": "string", "description": "Path to import-plan.json"},
                "backend": {"type": "string", "enum": ["bridge", "connector", "bibtex"], "default": "bridge"},
                "dry_run": {"type": "boolean", "default": True},
                "include_review": {"type": "boolean", "default": False},
                "output_dir": {"type": "string", "description": "Output directory when backend='bibtex'"},
                "bridge_url": {"type": "string"},
                "zotero_url": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_rollback",
        "description": "Roll back a ZotBatch import batch by moving items tagged zotbatch:batch-<id> to Zotero trash via the Bridge plugin.",
        "inputSchema": {
            "type": "object",
            "required": ["batch_id"],
            "properties": {
                "batch_id": {"type": "string", "description": "Batch ID or full zotbatch:batch-<id> tag"},
                "dry_run": {"type": "boolean", "default": True},
                "bridge_url": {"type": "string"},
            },
        },
    },
]


def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool invocation and return a JSON-serializable payload."""
    if name == "zotbatch_status":
        z_client = ZoteroLocalClient(base_url=arguments.get("zotero_url"))
        connector_ok = z_client.ping_connector()
        idx = z_client.fetch_dedup_index(limit=1, max_pages=1)
        bridge = BridgeImporter(base_url=arguments.get("bridge_url"))
        bridge_ok, bridge_info = bridge.health()
        return {
            "zotero_local_api": {"url": z_client.base_url, "reachable": idx.reachable, "error": idx.error},
            "zotero_connector": {"url": z_client.base_url, "reachable": connector_ok},
            "zotbatch_bridge": {"url": bridge.base_url, "reachable": bridge_ok, "info": bridge_info},
        }

    if name == "zotbatch_scan":
        target = Path(arguments["path"])
        records = scan_directory(
            target,
            recursive=bool(arguments.get("recursive", True)),
            root_collection=arguments.get("root_collection"),
            preserve_folders=bool(arguments.get("preserve_folders", True)),
        )
        return {
            "count": len(records),
            "records": [r.to_dict() for r in records],
        }

    if name == "zotbatch_plan":
        target = Path(arguments["path"])
        mode: AttachmentMode = "linked" if arguments.get("mode") == "linked" else "stored"
        offline = bool(arguments.get("offline", False))
        records = scan_directory(target, root_collection=arguments.get("root_collection"))
        resolver = MetadataResolver(
            ResolverConfig.from_env(offline=offline, enable_llm=bool(arguments.get("enable_llm", False)))
        )
        resolved = resolver.resolve_batch(records)
        lib_index = None if offline else ZoteroLocalClient().fetch_dedup_index()
        plan = build_import_plan(
            resolved,
            root_dir=str(target.resolve()),
            attachment_mode=mode,
            root_collection=arguments.get("root_collection"),
            min_confidence=float(arguments.get("min_confidence", 0.40)),
            library_index=lib_index,
        )
        plan_dict = plan.to_dict()
        out_path = arguments.get("output_plan_path")
        if out_path:
            write_json(Path(out_path), plan_dict)
        return plan_dict

    if name == "zotbatch_import":
        plan_path = Path(arguments["plan_path"])
        plan = ImportPlan.from_dict(json.loads(plan_path.read_text(encoding="utf-8")))
        backend = str(arguments.get("backend", "bridge"))
        dry_run = bool(arguments.get("dry_run", True))
        include_review = bool(arguments.get("include_review", False))

        if backend == "bridge":
            importer: Any = BridgeImporter(base_url=arguments.get("bridge_url"))
        elif backend == "connector":
            importer = ConnectorImporter(base_url=arguments.get("zotero_url"))
        elif backend == "bibtex":
            out_dir = Path(arguments.get("output_dir") or plan_path.parent)
            importer = BibtexImporter(output_dir=out_dir)
        else:
            raise ValueError(f"Unsupported backend: {backend}")

        report = importer.run(plan, dry_run=dry_run, include_review=include_review)
        out: dict[str, Any] = report.to_dict()
        return out

    if name == "zotbatch_rollback":
        bridge = BridgeImporter(base_url=arguments.get("bridge_url"))
        return bridge.rollback_batch(
            str(arguments["batch_id"]),
            dry_run=bool(arguments.get("dry_run", True)),
        )

    raise KeyError(f"Unknown tool: {name}")


def handle_rpc_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    # Notifications have no id and expect no reply
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "zotbatch", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            payload = execute_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, bool]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC message.

    Returns (message, framed_mode).
    """
    while True:
        first_line = stream.readline()
        if not first_line:
            return None, False
        stripped = first_line.strip()
        if not stripped:
            continue

        # Newline-delimited JSON (standard MCP stdio transport)
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), False

        # LSP-style Content-Length framing fallback
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return json.loads(body.decode("utf-8")), True


def _write_message(stream: BinaryIO, payload: dict[str, Any], *, framed: bool) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framed:
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Run the stdio MCP server loop until EOF."""
    in_stream = stdin or sys.stdin.buffer
    out_stream = stdout or sys.stdout.buffer

    while True:
        try:
            msg, framed = _read_message(in_stream)
        except Exception as exc:  # noqa: BLE001
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_message(out_stream, err, framed=False)
            continue

        if msg is None:
            return 0

        reply = handle_rpc_message(msg)
        if reply is not None:
            _write_message(out_stream, reply, framed=framed)
