"""Pure-Python stdio MCP (Model Context Protocol) server for zotbatch.

Implements JSON-RPC 2.0 over stdio with zero extra dependencies.
Includes collection previews, confirmed Bridge writes and snapshot undo.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from zotbatch import __version__
from zotbatch.discovery import (
    CandidatePaper,
    build_fetch_plan,
    resolve_literature_inputs,
    search_literature,
)
from zotbatch.importers.bibtex import BibtexImporter
from zotbatch.importers.bridge import BridgeImporter
from zotbatch.importers.connector import ConnectorImporter
from zotbatch.kb import kb_overview, kb_read, kb_search, sync_kb_vault, validate_vault
from zotbatch.models import AttachmentMode, ImportPlan
from zotbatch.organizer import OrganizeProposal, build_organize_plan, organize_apply, organize_undo
from zotbatch.planner import build_import_plan
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.reporter import write_json
from zotbatch.scanner import scan_directory
from zotbatch.zotero_local import (
    ZoteroLocalAPIError,
    ZoteroLocalClient,
    compute_library_health,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    # --- Existing 5 v0.1 tools (100% backward compatible) ---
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
                "offline": {"type": "boolean", "default": False},
                "enable_llm": {"type": "boolean", "default": False},
                "min_confidence": {"type": "number", "default": 0.40},
                "output_plan_path": {"type": "string"},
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
                "plan_path": {"type": "string"},
                "backend": {"type": "string", "enum": ["bridge", "connector", "bibtex"], "default": "bridge"},
                "dry_run": {"type": "boolean", "default": True},
                "include_review": {"type": "boolean", "default": False},
                "output_dir": {"type": "string"},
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
                "batch_id": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "bridge_url": {"type": "string"},
            },
        },
    },
    # --- M1 Read-Only, Search/Fetch, Organize-Plan & KB Progressive Disclosure tools ---
    {
        "name": "zotbatch_library_query",
        "description": "Read-only query against Zotero Local API returning nested collections, items, attachments, and PDF annotations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "timeout": {"type": "number", "description": "Local API timeout in seconds (default 30)"},
                "include_annotations": {"type": "boolean", "default": False},
                "collection": {"type": "string"},
                "tag": {"type": "string"},
                "item_type": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
                "zotero_url": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_library_health",
        "description": "Read-only taxonomy health audit (skips PDF annotations; reports uncollected items, empty collections, singleton tags, possible duplicate titles, missing PDFs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zotero_url": {"type": "string"},
                "timeout": {"type": "number", "description": "Local API timeout in seconds (default 30)"},
            },
        },
    },
    {
        "name": "zotbatch_search",
        "description": "Search OpenAlex, CrossRef, and arXiv with strict DOI/arXiv deduplication (title-similar items flagged possible_duplicate, never merged).",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
                "year_from": {"type": "integer"},
                "sources": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "zotbatch_fetch",
        "description": "Resolve DOIs/arXiv IDs/titles, check Zotero dedup, run legal OA PDF waterfall, and plan/import (dry_run=true by default; paywalled items tagged zotbatch:needs-pdf).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inputs": {"type": "array", "items": {"type": "string"}},
                "candidates": {"type": "array", "items": {"type": "object"}},
                "backend": {"type": "string", "enum": ["bridge", "connector", "bibtex"], "default": "connector"},
                "mode": {"type": "string", "enum": ["stored", "linked"], "default": "stored"},
                "root_collection": {"type": "string"},
                "download_dir": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "allow_pdf_hook": {"type": "boolean", "default": False},
                "zotero_url": {"type": "string"},
                "bridge_url": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_organize_plan",
        "description": "Read-only Declarative Taxonomy Diff validator against Zotero snapshot (blocks removals unless allow_move=true; does NOT mutate Zotero).",
        "inputSchema": {
            "type": "object",
            "required": ["proposals"],
            "properties": {
                "proposals": {"type": "array", "items": {"type": "object"}},
                "allow_move": {"type": "boolean", "default": False},
                "zotero_url": {"type": "string"},
                "timeout": {"type": "number", "description": "Local API timeout in seconds (default 30)"},
            },
        },
    },
    {
        "name": "zotbatch_organize_apply",
        "description": "Preview collection changes locally (default dry-run). Write only after user confirmation with execute=true. Removals require allow_move=true. Tags are unsupported.",
        "inputSchema": {
            "type": "object",
            "required": ["proposal_path"],
            "properties": {
                "proposal_path": {"type": "string", "description": "Original proposal JSON file"},
                "execute": {"type": "boolean", "default": False},
                "allow_move": {"type": "boolean", "default": False},
                "idempotency_key": {"type": "string"},
                "bridge_url": {"type": "string"},
                "bridge_token": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_organize_undo",
        "description": "Restore a Bridge snapshot immediately after user confirmation. No dry-run. Review conflicts before using force=true.",
        "inputSchema": {
            "type": "object",
            "required": ["snapshot_id"],
            "properties": {
                "snapshot_id": {"type": "string"},
                "force": {"type": "boolean", "default": False},
                "bridge_url": {"type": "string"},
                "bridge_token": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_kb_sync",
        "description": "Project Zotero library idempotently into an Obsidian-compatible Markdown vault + external SQLite FTS5 trigram index (fetches PDF annotations on demand; preserves user notes byte-for-byte).",
        "inputSchema": {
            "type": "object",
            "required": ["vault_dir"],
            "properties": {
                "vault_dir": {"type": "string"},
                "state_dir": {"type": "string"},
                "include_annotations": {"type": "boolean", "default": True},
                "zotero_url": {"type": "string"},
                "timeout": {"type": "number", "description": "Local API timeout in seconds (default 30)"},
            },
        },
    },
    {
        "name": "zotbatch_kb_overview",
        "description": "L1 progressive disclosure: return KB paper count, collections, and top tags without loading paper bodies.",
        "inputSchema": {
            "type": "object",
            "required": ["vault_dir"],
            "properties": {
                "vault_dir": {"type": "string"},
                "state_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "zotbatch_kb_search",
        "description": "L2 progressive disclosure: search KB via FTS5 trigram (>=3 chars) or parameterized LIKE (<3 chars CJK).",
        "inputSchema": {
            "type": "object",
            "required": ["vault_dir", "query"],
            "properties": {
                "vault_dir": {"type": "string"},
                "query": {"type": "string"},
                "state_dir": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
        },
    },
    {
        "name": "zotbatch_kb_read",
        "description": "L3 progressive disclosure: read a paper card (all, managed, or notes section) by Zotero Item Key or any historical Citekey alias.",
        "inputSchema": {
            "type": "object",
            "required": ["vault_dir", "identifier"],
            "properties": {
                "vault_dir": {"type": "string"},
                "identifier": {"type": "string"},
                "state_dir": {"type": "string"},
                "section": {"type": "string", "enum": ["all", "managed", "notes"], "default": "all"},
            },
        },
    },
    {
        "name": "zotbatch_kb_validate",
        "description": "Audit Obsidian vault managed/MOC broken links and state_dir isolation (user-owned future links are hints only).",
        "inputSchema": {
            "type": "object",
            "required": ["vault_dir"],
            "properties": {
                "vault_dir": {"type": "string"},
                "state_dir": {"type": "string"},
            },
        },
    },
]


def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool invocation and return a JSON-serializable payload."""
    if name == "zotbatch_status":
        z_client = ZoteroLocalClient(base_url=arguments.get("zotero_url"))
        connector_ok = z_client.ping_connector()
        local_ok, local_err = z_client.probe()
        bridge = BridgeImporter(base_url=arguments.get("bridge_url"))
        bridge_ok, bridge_info = bridge.health()
        return {
            "zotero_local_api": {"url": z_client.base_url, "reachable": local_ok, "error": local_err},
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

    if name == "zotbatch_library_query":
        client = ZoteroLocalClient(base_url=arguments.get("zotero_url"), timeout=arguments.get("timeout"))
        snap = client.fetch_library_snapshot(include_annotations=bool(arguments.get("include_annotations", False)))
        items = client.query_items(
            snap,
            query=arguments.get("query"),
            collection=arguments.get("collection"),
            tag=arguments.get("tag"),
            item_type=arguments.get("item_type"),
            limit=int(arguments.get("limit", 50)),
        )
        return {
            "truncated": snap.truncated,
            "annotations_loaded": snap.annotations_loaded,
            "warnings": snap.warnings,
            "collection_count": len(snap.collections),
            "collections": [c.to_dict() for c in snap.collections],
            "count": len(items),
            "items": [i.to_dict() for i in items],
        }

    if name == "zotbatch_library_health":
        client = ZoteroLocalClient(base_url=arguments.get("zotero_url"), timeout=arguments.get("timeout"))
        snap = client.fetch_library_snapshot(include_annotations=False)
        return compute_library_health(snap)

    if name == "zotbatch_search":
        sources = tuple(arguments.get("sources") or ("openalex", "crossref", "arxiv"))
        cands = search_literature(
            str(arguments["query"]),
            limit=int(arguments.get("limit", 10)),
            year_from=arguments.get("year_from"),
            sources=sources,
        )
        return {"query": arguments["query"], "count": len(cands), "candidates": [c.to_dict() for c in cands]}

    if name == "zotbatch_fetch":
        fetch_cands: list[CandidatePaper] = []
        if arguments.get("candidates"):
            fetch_cands.extend(CandidatePaper.from_dict(c) for c in arguments["candidates"])
        if arguments.get("inputs"):
            fetch_cands.extend(resolve_literature_inputs([str(x) for x in arguments["inputs"]]))
        if not fetch_cands:
            raise ValueError("zotbatch_fetch requires 'inputs' or 'candidates'.")

        dry_run = bool(arguments.get("dry_run", True))
        dl_dir = Path(arguments.get("download_dir") or (Path.cwd() / ".zotbatch" / "oa-pdfs"))
        fetch_mode: AttachmentMode = "linked" if arguments.get("mode") == "linked" else "stored"
        lib_index = ZoteroLocalClient(base_url=arguments.get("zotero_url")).fetch_dedup_index()
        plan, fetch_audit = build_fetch_plan(
            fetch_cands,
            download_dir=dl_dir,
            attachment_mode=fetch_mode,
            root_collection=arguments.get("root_collection"),
            library_index=lib_index,
            download_pdfs=not dry_run,
            allow_pdf_hook=bool(arguments.get("allow_pdf_hook", False)),
        )
        backend = str(arguments.get("backend", "connector"))
        if backend == "bridge":
            importer_f: Any = BridgeImporter(base_url=arguments.get("bridge_url"))
        elif backend == "connector":
            importer_f = ConnectorImporter(base_url=arguments.get("zotero_url"))
        elif backend == "bibtex":
            importer_f = BibtexImporter(output_dir=dl_dir)
        else:
            raise ValueError(f"Unsupported backend: {backend}")
        report = importer_f.run(plan, dry_run=dry_run, include_review=True)
        return {"plan": plan.to_dict(), "fetch_audit": fetch_audit, "report": report.to_dict()}

    if name == "zotbatch_organize_plan":
        snap = ZoteroLocalClient(base_url=arguments.get("zotero_url"), timeout=arguments.get("timeout")).fetch_library_snapshot(
            include_annotations=False
        )
        proposals = [OrganizeProposal.from_dict(p) for p in (arguments.get("proposals") or [])]
        org_plan = build_organize_plan(snap, proposals, allow_move=bool(arguments.get("allow_move", False)))
        return org_plan.to_dict()

    if name == "zotbatch_organize_apply":
        _, apply_result = organize_apply(
            Path(arguments["proposal_path"]),
            execute=arguments.get("execute", False),
            allow_move=arguments.get("allow_move", False),
            idempotency_key=arguments.get("idempotency_key"),
            bridge_url=arguments.get("bridge_url"),
            bridge_token=arguments.get("bridge_token"),
        )
        return apply_result

    if name == "zotbatch_organize_undo":
        _, undo_result = organize_undo(
            arguments["snapshot_id"],
            force=arguments.get("force", False),
            bridge_url=arguments.get("bridge_url"),
            bridge_token=arguments.get("bridge_token"),
        )
        return undo_result

    if name == "zotbatch_kb_sync":
        snap = ZoteroLocalClient(base_url=arguments.get("zotero_url"), timeout=arguments.get("timeout")).fetch_library_snapshot(
            include_annotations=bool(arguments.get("include_annotations", True))
        )
        s_dir = Path(arguments["state_dir"]) if arguments.get("state_dir") else None
        return sync_kb_vault(snap, Path(arguments["vault_dir"]), state_dir=s_dir)

    if name == "zotbatch_kb_overview":
        s_dir = Path(arguments["state_dir"]) if arguments.get("state_dir") else None
        return kb_overview(Path(arguments["vault_dir"]), state_dir=s_dir)

    if name == "zotbatch_kb_search":
        s_dir = Path(arguments["state_dir"]) if arguments.get("state_dir") else None
        return kb_search(
            Path(arguments["vault_dir"]),
            str(arguments["query"]),
            state_dir=s_dir,
            limit=int(arguments.get("limit", 10)),
        )

    if name == "zotbatch_kb_read":
        s_dir = Path(arguments["state_dir"]) if arguments.get("state_dir") else None
        return kb_read(
            Path(arguments["vault_dir"]),
            str(arguments["identifier"]),
            state_dir=s_dir,
            section=str(arguments.get("section", "all")),
        )

    if name == "zotbatch_kb_validate":
        s_dir = Path(arguments["state_dir"]) if arguments.get("state_dir") else None
        return validate_vault(Path(arguments["vault_dir"]), state_dir=s_dir)

    raise KeyError(f"Unknown tool: {name}")


def handle_rpc_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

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
                    "isError": tool_name in {"zotbatch_organize_apply", "zotbatch_organize_undo"}
                    and not payload["ok"],
                },
            }
        except ZoteroLocalAPIError as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": f"{type(exc).__name__}: {exc}", "diagnostics": exc.to_dict()},
                                ensure_ascii=False,
                                indent=2,
                            ),
                        }
                    ],
                    "isError": True,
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
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC message."""
    while True:
        first_line = stream.readline()
        if not first_line:
            return None, False
        stripped = first_line.strip()
        if not stripped:
            continue

        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), False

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
