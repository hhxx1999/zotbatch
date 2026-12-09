"""Command-line interface for zotbatch.

Exit codes (deterministic for scripts & AI agents):
- 0: Success (all actionable items completed or dry-run succeeded with no failures)
- 2: Partial / attention needed (some items failed or flagged needs_review)
- 1: Fatal CLI / runtime / connectivity error
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from zotbatch import __version__
from zotbatch.importers.bibtex import BibtexImporter
from zotbatch.importers.bridge import BridgeImporter
from zotbatch.importers.connector import ConnectorImporter
from zotbatch.mcp_server import serve_stdio
from zotbatch.models import (
    SCHEMA_VERSION,
    AttachmentMode,
    ImportPlan,
    ImportRunReport,
    ResolvedEntry,
    ScanRecord,
)
from zotbatch.planner import build_import_plan
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.reporter import (
    render_plan_markdown,
    render_report_csv,
    render_report_markdown,
    write_json,
)
from zotbatch.scanner import scan_directory
from zotbatch.zotero_local import ZoteroLocalClient


def _emit(payload: Any, *, as_json: bool, text_fallback: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text_fallback)


def _warn_dedup(plan: ImportPlan) -> None:
    """Surface an incomplete duplicate check on stderr; the JSON payload carries the same facts."""
    for warning in plan.dedup_warnings:
        print(f"WARNING: {warning}", file=sys.stderr)


def _cmd_status(args: argparse.Namespace) -> int:
    z_client = ZoteroLocalClient(base_url=args.zotero_url)
    connector_ok = z_client.ping_connector()
    local_ok, local_error = z_client.probe()
    bridge = BridgeImporter(base_url=args.bridge_url, token=args.bridge_token)
    bridge_ok, bridge_info = bridge.health()

    payload = {
        "schema_version": SCHEMA_VERSION,
        "zotbatch_version": __version__,
        "zotero_local_api": {
            "url": z_client.base_url,
            "reachable": local_ok,
            "error": local_error,
        },
        "zotero_connector": {
            "url": z_client.base_url,
            "reachable": connector_ok,
        },
        "zotbatch_bridge": {
            "url": bridge.base_url,
            "reachable": bridge_ok,
            "token_configured": bool(bridge.token),
            "info": bridge_info,
        },
    }
    text = (
        f"zotbatch v{__version__}\n"
        f"- Zotero Local API ({z_client.base_url}): {'OK' if local_ok else 'UNREACHABLE'}\n"
        f"- Zotero Connector ({z_client.base_url}): {'OK' if connector_ok else 'UNREACHABLE'}\n"
        f"- ZotBatch Bridge  ({bridge.base_url}): {'OK' if bridge_ok else 'UNREACHABLE'}"
    )
    _emit(payload, as_json=args.json, text_fallback=text)
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        raise FileNotFoundError(f"Path does not exist: {target}")

    records = scan_directory(
        target,
        recursive=not args.no_recursive,
        root_collection=args.root_collection,
        preserve_folders=not args.flat,
        max_pages=args.max_pages,
        ocr_cmd=args.ocr_cmd,
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "root_dir": str(target.resolve()),
        "count": len(records),
        "scanned_likely_count": sum(1 for r in records if r.is_likely_scanned),
        "records": [r.to_dict() for r in records],
    }
    if args.output:
        write_json(Path(args.output), payload)

    lines = [
        f"Scanned {len(records)} PDF(s) under {target.resolve()} "
        f"(likely scanned: {payload['scanned_likely_count']})"
    ]
    for r in records:
        ids = ", ".join(
            f"{k}={v}"
            for k, v in (
                ("DOI", r.identifiers.doi),
                ("arXiv", r.identifiers.arxiv_id),
                ("PMID", r.identifiers.pmid),
            )
            if v
        ) or "no-id"
        coll = "/".join(r.collection_path) or "(root)"
        lines.append(f"  - {r.relative_path} [{coll}] ({ids})")

    _emit(payload, as_json=args.json, text_fallback="\n".join(lines))
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    scan_data = json.loads(Path(args.scan_json).read_text(encoding="utf-8"))
    records = [ScanRecord.from_dict(r) for r in scan_data.get("records", [])]
    config = ResolverConfig.from_env(offline=args.offline, enable_llm=args.llm)
    if args.no_fuzzy:
        config.enable_fuzzy_search = False
    resolver = MetadataResolver(config=config)
    entries = resolver.resolve_batch(records)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "root_dir": scan_data.get("root_dir", ""),
        "count": len(entries),
        "entries": [e.to_dict() for e in entries],
    }
    if args.output:
        write_json(Path(args.output), payload)

    lines = [f"Resolved {len(entries)} PDF(s) (offline={args.offline}, llm={config.enable_llm_fallback}):"]
    for e in entries:
        lines.append(
            f"  - [{e.metadata.confidence:.2f} | {e.metadata.source}] {e.metadata.title} ({e.metadata.year or 'n.d.'})"
        )
    _emit(payload, as_json=args.json, text_fallback="\n".join(lines))
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    resolved_data = json.loads(Path(args.resolved_json).read_text(encoding="utf-8"))
    entries = [ResolvedEntry.from_dict(e) for e in resolved_data.get("entries", [])]

    lib_index = None
    if not args.no_zotero_check:
        lib_index = ZoteroLocalClient(base_url=args.zotero_url).fetch_dedup_index()

    mode: AttachmentMode = "linked" if args.mode == "linked" else "stored"
    plan = build_import_plan(
        entries,
        root_dir=resolved_data.get("root_dir", ""),
        attachment_mode=mode,
        root_collection=args.root_collection,
        min_confidence=args.min_confidence,
        library_index=lib_index,
        batch_id=args.batch_id,
    )
    _warn_dedup(plan)
    plan_dict = plan.to_dict()
    if args.output:
        write_json(Path(args.output), plan_dict)
    if args.markdown:
        md_path = Path(args.markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_plan_markdown(plan), encoding="utf-8")

    _emit(plan_dict, as_json=args.json, text_fallback=render_plan_markdown(plan))
    summary = plan.summary()
    return 2 if (summary["failed"] > 0 or summary["needs_review"] > 0) else 0


def _make_importer(args: argparse.Namespace, fallback_dir: Path) -> Any:
    if args.backend == "bridge":
        return BridgeImporter(base_url=args.bridge_url, token=args.bridge_token)
    if args.backend == "connector":
        return ConnectorImporter(base_url=args.zotero_url)
    if args.backend == "bibtex":
        out_dir = Path(args.bibtex_dir) if args.bibtex_dir else fallback_dir
        return BibtexImporter(output_dir=out_dir)
    raise ValueError(f"Unknown backend: {args.backend}")


def _cmd_import(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan_json)
    plan = ImportPlan.from_dict(json.loads(plan_path.read_text(encoding="utf-8")))
    importer = _make_importer(args, fallback_dir=plan_path.parent)

    checkpoint = Path(args.checkpoint) if args.checkpoint else None
    report = importer.run(
        plan,
        dry_run=args.dry_run,
        include_review=args.include_review,
        checkpoint_path=checkpoint,
        resume=args.resume,
    )
    report_dict = report.to_dict()
    if args.output:
        write_json(Path(args.output), report_dict)
    if args.markdown:
        md_path = Path(args.markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_report_markdown(report), encoding="utf-8")

    _emit(report_dict, as_json=args.json, text_fallback=render_report_markdown(report))
    s = report.summary()
    return 2 if (s["failed"] > 0 or s["needs_review"] > 0) else 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    bridge = BridgeImporter(base_url=args.bridge_url, token=args.bridge_token)
    result = bridge.rollback_batch(args.batch_id, dry_run=args.dry_run)
    _emit(
        result,
        as_json=args.json,
        text_fallback=json.dumps(result, ensure_ascii=False, indent=2),
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """One-shot pipeline: scan -> resolve -> plan -> import (dry-run by default unless --execute)."""
    target = Path(args.path)
    if not target.exists():
        raise FileNotFoundError(f"Path does not exist: {target}")

    work_dir = Path(args.work_dir) if args.work_dir else (Path.cwd() / ".zotbatch")
    work_dir.mkdir(parents=True, exist_ok=True)

    records = scan_directory(
        target,
        recursive=not args.no_recursive,
        root_collection=args.root_collection,
        preserve_folders=not args.flat,
        max_pages=args.max_pages,
        ocr_cmd=args.ocr_cmd,
    )
    resolver = MetadataResolver(
        ResolverConfig.from_env(offline=args.offline, enable_llm=args.llm)
    )
    entries = resolver.resolve_batch(records)

    lib_index = None
    if not args.no_zotero_check:
        lib_index = ZoteroLocalClient(base_url=args.zotero_url).fetch_dedup_index()

    mode: AttachmentMode = "linked" if args.mode == "linked" else "stored"
    plan = build_import_plan(
        entries,
        root_dir=str(target.resolve()),
        attachment_mode=mode,
        root_collection=args.root_collection,
        min_confidence=args.min_confidence,
        library_index=lib_index,
        batch_id=args.batch_id,
    )
    _warn_dedup(plan)
    plan_file = work_dir / f"plan-{plan.batch_id}.json"
    write_json(plan_file, plan.to_dict())

    importer = _make_importer(args, fallback_dir=work_dir)
    dry_run = not args.execute
    checkpoint = work_dir / f"checkpoint-{plan.batch_id}.jsonl"
    report = importer.run(
        plan,
        dry_run=dry_run,
        include_review=args.include_review,
        checkpoint_path=checkpoint,
        resume=args.resume,
    )
    report.artifacts.setdefault("plan_json", str(plan_file.resolve()))

    report_json_file = work_dir / f"report-{plan.batch_id}.json"
    report_md_file = work_dir / f"report-{plan.batch_id}.md"
    write_json(report_json_file, report.to_dict())
    report_md_file.write_text(render_report_markdown(report), encoding="utf-8")
    report.artifacts["report_json"] = str(report_json_file.resolve())
    report.artifacts["report_markdown"] = str(report_md_file.resolve())
    write_json(report_json_file, report.to_dict())

    _emit(report.to_dict(), as_json=args.json, text_fallback=render_report_markdown(report))
    s = report.summary()
    return 2 if (s["failed"] > 0 or s["needs_review"] > 0) else 0


def _cmd_report(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.report_json).read_text(encoding="utf-8"))
    report = ImportRunReport.from_dict(data)
    if args.format == "csv":
        rendered = render_report_csv(report)
    elif args.format == "json":
        rendered = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    else:
        rendered = render_report_markdown(report)

    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    else:
        print(rendered)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zotbatch",
        description="Agent-first batch PDF importer for Zotero 7/8+ (CLI + Bridge + MCP).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", help="Check Zotero Local API, Connector, and Bridge health")
    p_status.add_argument("--zotero-url", default=None)
    p_status.add_argument("--bridge-url", default=None)
    p_status.add_argument("--bridge-token", default=None)
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_status.set_defaults(func=_cmd_status)

    # scan
    p_scan = sub.add_parser("scan", help="Scan a PDF folder, hash files, extract identifiers & collections")
    p_scan.add_argument("path", help="Directory or PDF file path")
    p_scan.add_argument("--root-collection", default=None, help="Prefix collection path (e.g. 'Research/2026')")
    p_scan.add_argument("--no-recursive", action="store_true", help="Scan only top-level directory")
    p_scan.add_argument("--flat", action="store_true", help="Do not map subfolders to nested collections")
    p_scan.add_argument("--max-pages", type=int, default=3, help="Leading pages to inspect per PDF")
    p_scan.add_argument("--ocr-cmd", default=None, help="Optional OCR command template containing {pdf}")
    p_scan.add_argument("-o", "--output", default=None, help="Write scan JSON to path")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    p_scan.set_defaults(func=_cmd_scan)

    # resolve
    p_res = sub.add_parser("resolve", help="Resolve bibliographic metadata from scan.json")
    p_res.add_argument("scan_json", help="Input JSON from `zotbatch scan`")
    p_res.add_argument("--offline", action="store_true", help="Skip online CrossRef/OpenAlex/arXiv/PubMed calls")
    p_res.add_argument("--no-fuzzy", action="store_true", help="Disable OpenAlex fuzzy title lookup")
    p_res.add_argument("--llm", action="store_true", default=None, help="Enable opt-in OpenAI-compatible LLM fallback")
    p_res.add_argument("-o", "--output", default=None, help="Write resolved JSON to path")
    p_res.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    p_res.set_defaults(func=_cmd_resolve)

    # plan
    p_plan = sub.add_parser("plan", help="Deduplicate and produce a dry-run ImportPlan JSON")
    p_plan.add_argument("resolved_json", help="Input JSON from `zotbatch resolve`")
    p_plan.add_argument("--mode", choices=["stored", "linked"], default="stored")
    p_plan.add_argument("--root-collection", default=None)
    p_plan.add_argument("--min-confidence", type=float, default=0.40)
    p_plan.add_argument("--batch-id", default=None)
    p_plan.add_argument("--no-zotero-check", action="store_true", help="Skip Zotero Local API dedup query")
    p_plan.add_argument("--zotero-url", default=None)
    p_plan.add_argument("-o", "--output", default=None, help="Write plan JSON to path")
    p_plan.add_argument("--markdown", default=None, help="Also write Markdown preview table to path")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    p_plan.set_defaults(func=_cmd_plan)

    # import
    p_imp = sub.add_parser("import", help="Execute an ImportPlan JSON against Zotero")
    p_imp.add_argument("plan_json", help="Input plan JSON from `zotbatch plan`")
    p_imp.add_argument("--backend", choices=["bridge", "connector", "bibtex"], default="bridge")
    p_imp.add_argument("--dry-run", action="store_true", help="Simulate without writing to Zotero")
    p_imp.add_argument("--include-review", action="store_true", help="Also import items marked needs_review")
    p_imp.add_argument("--checkpoint", default=None, help="JSONL checkpoint file path")
    p_imp.add_argument("--resume", action="store_true", help="Skip items already marked created in checkpoint")
    p_imp.add_argument("--bibtex-dir", default=None, help="Output directory when --backend bibtex")
    p_imp.add_argument("--zotero-url", default=None)
    p_imp.add_argument("--bridge-url", default=None)
    p_imp.add_argument("--bridge-token", default=None)
    p_imp.add_argument("-o", "--output", default=None, help="Write report JSON to path")
    p_imp.add_argument("--markdown", default=None, help="Write Markdown report to path")
    p_imp.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    p_imp.set_defaults(func=_cmd_import)

    # rollback
    p_rb = sub.add_parser("rollback", help="Move all items of a batch to Zotero trash via Bridge")
    p_rb.add_argument("batch_id", help="Batch ID (e.g. a1b2c3d4e5) or full tag zotbatch:batch-<id>")
    p_rb.add_argument("--dry-run", action="store_true", help="Preview matching items without trashing")
    p_rb.add_argument("--bridge-url", default=None)
    p_rb.add_argument("--bridge-token", default=None)
    p_rb.add_argument("--json", action="store_true")
    p_rb.set_defaults(func=_cmd_rollback)

    # run (all-in-one)
    p_run = sub.add_parser("run", help="One-shot pipeline: scan -> resolve -> plan -> import (dry-run by default)")
    p_run.add_argument("path", help="Directory or PDF file path")
    p_run.add_argument("--execute", action="store_true", help="Actually execute import (default is safe dry-run)")
    p_run.add_argument("--backend", choices=["bridge", "connector", "bibtex"], default="bridge")
    p_run.add_argument("--mode", choices=["stored", "linked"], default="stored")
    p_run.add_argument("--root-collection", default=None)
    p_run.add_argument("--no-recursive", action="store_true")
    p_run.add_argument("--flat", action="store_true")
    p_run.add_argument("--max-pages", type=int, default=3)
    p_run.add_argument("--ocr-cmd", default=None)
    p_run.add_argument("--offline", action="store_true")
    p_run.add_argument("--llm", action="store_true", default=None)
    p_run.add_argument("--min-confidence", type=float, default=0.40)
    p_run.add_argument("--include-review", action="store_true")
    p_run.add_argument("--resume", action="store_true")
    p_run.add_argument("--batch-id", default=None)
    p_run.add_argument("--no-zotero-check", action="store_true")
    p_run.add_argument("--work-dir", default=None, help="Directory for plan/checkpoint/report artifacts")
    p_run.add_argument("--bibtex-dir", default=None)
    p_run.add_argument("--zotero-url", default=None)
    p_run.add_argument("--bridge-url", default=None)
    p_run.add_argument("--bridge-token", default=None)
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    # report
    p_rep = sub.add_parser("report", help="Render an existing report JSON into Markdown, CSV, or JSON")
    p_rep.add_argument("report_json")
    p_rep.add_argument("--format", choices=["markdown", "csv", "json"], default="markdown")
    p_rep.add_argument("-o", "--output", default=None)
    p_rep.set_defaults(func=_cmd_report)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Start pure-Python stdio MCP server for AI agents")
    p_mcp.set_defaults(func=lambda _args: serve_stdio())

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        if getattr(args, "json", False):
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
