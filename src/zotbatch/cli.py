"""Command-line interface for zotbatch.

Exit codes (deterministic for scripts & AI agents):
- 0: Success (all actionable items completed or dry-run succeeded with no failures)
- 2: Partial / attention needed (some items failed or flagged needs_review / validation errors)
- 1: Fatal CLI / runtime / connectivity / security policy error
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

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
from zotbatch.mcp_server import serve_stdio
from zotbatch.models import (
    SCHEMA_VERSION,
    AttachmentMode,
    ImportPlan,
    ImportRunReport,
    ResolvedEntry,
    ScanRecord,
)
from zotbatch.organizer import (
    OrganizeProposal,
    build_organize_plan,
    organize_apply,
    organize_undo,
    render_organize_plan_markdown,
)
from zotbatch.planner import build_import_plan
from zotbatch.providers import MetadataResolver, ResolverConfig
from zotbatch.providers_cn import parse_cnki_text, parse_ris, parse_wanfang_text
from zotbatch.reporter import (
    render_plan_markdown,
    render_report_csv,
    render_report_markdown,
    write_json,
)
from zotbatch.scanner import scan_directory
from zotbatch.watch import poll_once
from zotbatch.zotero_local import (
    ZoteroLocalAPIError,
    ZoteroLocalClient,
    compute_library_health,
)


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
    z_client = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout)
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
        lib_index = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout).fetch_dedup_index()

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


def _cmd_web(args: argparse.Namespace) -> int:
    from zotbatch.web import serve

    serve(Path(args.plan), host=args.host, port=args.port)
    return 0


def _make_importer(args: argparse.Namespace, fallback_dir: Path) -> Any:
    if getattr(args, "recognize", False) and args.backend != "connector":
        raise ValueError("--recognize requires --backend connector")
    if args.backend == "bridge":
        return BridgeImporter(base_url=args.bridge_url, token=args.bridge_token)
    if args.backend == "connector":
        return ConnectorImporter(
            base_url=args.zotero_url,
            recognize=bool(getattr(args, "recognize", False)),
        )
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
        lib_index = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout).fetch_dedup_index()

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


def _cmd_watch(args: argparse.Namespace) -> int:
    folder = Path(args.dir).resolve()
    state = Path(args.state).resolve() if args.state else folder / ".zotbatch-watch.jsonl"
    if args.interval <= 0:
        raise ValueError("--interval must be greater than zero")

    def run_pdf(pdf: Path) -> int:
        with tempfile.TemporaryDirectory(prefix="zotbatch-watch-") as work_dir:
            run_args = build_parser().parse_args([
                "run", str(pdf), "--execute", "--offline", "--no-zotero-check",
                "--work-dir", work_dir,
            ])
            run_args.llm = False  # Offline must also override environment-enabled LLM fallback.
            return _cmd_run(run_args)

    while True:
        result = poll_once(folder, state, execute=args.execute, run_pdf=run_pdf)
        if args.once or result:
            return result
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0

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


# --- M1 Commands: library / search / fetch / organize plan / kb ---


def _cmd_library_collections(args: argparse.Namespace) -> int:
    client = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout)
    cols, truncated = client.fetch_collections()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "count": len(cols),
        "truncated": truncated,
        "collections": [c.to_dict() for c in cols],
    }
    lines = [f"Found {len(cols)} collection(s) (truncated={truncated}):"]
    for c in cols:
        lines.append(f"  - [{c.key}] {' / '.join(c.full_path)}")
    _emit(payload, as_json=args.json, text_fallback="\n".join(lines))
    return 2 if truncated else 0


def _cmd_library_list(args: argparse.Namespace) -> int:
    client = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout)
    snap = client.fetch_library_snapshot(include_annotations=args.with_annotations)
    matched = client.query_items(
        snap,
        query=args.query,
        collection=args.collection,
        tag=args.tag,
        item_type=args.item_type,
        limit=args.limit,
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "truncated": snap.truncated,
        "annotations_loaded": snap.annotations_loaded,
        "warnings": snap.warnings,
        "count": len(matched),
        "items": [i.to_dict() for i in matched],
    }
    lines = [f"Matched {len(matched)} item(s) (library total={len(snap.items)}, truncated={snap.truncated}):"]
    for it in matched:
        lines.append(f"  - [{it.key}] ({it.year or 'n.d.'}) {it.title} [pdf={it.has_pdf}, ann={len(it.annotations)}]")
    _emit(payload, as_json=args.json, text_fallback="\n".join(lines))
    return 2 if snap.truncated else 0


def _cmd_library_health(args: argparse.Namespace) -> int:
    client = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout)
    # Architectural invariant: library health NEVER fetches PDF annotations
    snap = client.fetch_library_snapshot(include_annotations=False)
    health = compute_library_health(snap)
    s = health["summary"]
    text = (
        f"Zotero Library Health (read-only, truncated={health['truncated']}, annotations_loaded={health['annotations_loaded']}):\n"
        f"- Items: {s['total_items']} | Collections: {s['total_collections']} | Unique tags: {s['total_unique_tags']}\n"
        f"- Uncollected: {s['uncollected_count']} | Empty collections: {s['empty_collection_count']}\n"
        f"- Singleton tags: {s['singleton_tag_count']} | Possible duplicate title groups: {s['possible_duplicate_groups']}\n"
        f"- Missing PDF: {s['missing_pdf_count']}"
    )
    _emit(health, as_json=args.json, text_fallback=text)
    return 2 if health["truncated"] else 0


def _cmd_search(args: argparse.Namespace) -> int:
    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip())
    candidates = search_literature(
        args.query,
        limit=args.limit,
        year_from=args.year_from,
        sources=sources,
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "query": args.query,
        "count": len(candidates),
        "candidates": [c.to_dict() for c in candidates],
    }
    if args.output:
        write_json(Path(args.output), payload)

    lines = [f"Found {len(candidates)} candidate(s) for {args.query!r}:"]
    for c in candidates:
        dup_flag = " [possible_duplicate]" if c.possible_duplicate else ""
        lines.append(
            f"  - [{c.oa_status} | {c.metadata.source}] ({c.metadata.year or 'n.d.'}) "
            f"{c.metadata.title} (DOI={c.metadata.doi or '-'}, arXiv={c.metadata.arxiv_id or '-'}){dup_flag}"
        )
    _emit(payload, as_json=args.json, text_fallback="\n".join(lines))
    return 0


def _cmd_cn_import(args: argparse.Namespace) -> int:
    input_path = Path(args.file)
    output_path = Path(args.out)
    if input_path.resolve() == output_path.resolve():
        raise ValueError("--out must differ from --file")
    text = input_path.read_text(encoding="utf-8-sig")
    suffix = input_path.suffix.lower()
    if suffix == ".ris":
        candidates = parse_ris(text, source=args.source)
    elif suffix == ".txt":
        parser = parse_cnki_text if args.source == "cnki" else parse_wanfang_text
        candidates = parser(text)
    else:
        raise ValueError("--file must end in .ris or .txt")
    if not candidates:
        raise ValueError("No supported bibliography entries found in input file")
    payload = {
        "candidates": [candidate.to_dict() for candidate in candidates],
        "source": args.source,
        "needs_pdf": True,
    }
    write_json(output_path, payload)
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    candidates: list[CandidatePaper] = []
    if args.from_file:
        raw = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
        cand_list = raw.get("candidates", raw) if isinstance(raw, dict) else raw
        candidates.extend(CandidatePaper.from_dict(c) for c in cand_list)
    if args.inputs:
        candidates.extend(resolve_literature_inputs(args.inputs))
    if not candidates:
        raise ValueError("Provide one or more DOIs/arXiv IDs/titles or --from-file <candidates.json>.")

    work_dir = Path(args.work_dir) if args.work_dir else (Path.cwd() / ".zotbatch")
    dl_dir = Path(args.download_dir) if args.download_dir else (work_dir / "oa-pdfs")
    lib_index = (
        None
        if args.no_zotero_check
        else ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout).fetch_dedup_index()
    )

    mode: AttachmentMode = "linked" if args.mode == "linked" else "stored"
    plan, fetch_audit = build_fetch_plan(
        candidates,
        download_dir=dl_dir,
        attachment_mode=mode,
        root_collection=args.root_collection,
        library_index=lib_index,
        batch_id=args.batch_id,
        download_pdfs=args.execute,
        allow_pdf_hook=args.allow_pdf_hook,
    )
    importer = _make_importer(args, fallback_dir=work_dir)
    report = importer.run(plan, dry_run=not args.execute, include_review=True)
    payload = {
        "plan": plan.to_dict(),
        "fetch_audit": fetch_audit,
        "report": report.to_dict(),
    }
    if args.output:
        write_json(Path(args.output), payload)

    _emit(payload, as_json=args.json, text_fallback=render_report_markdown(report))
    s = report.summary()
    return 2 if s["failed"] > 0 else 0


def _cmd_organize_write(args: argparse.Namespace) -> int:
    if args.organize_cmd == "apply":
        code, result = organize_apply(
            Path(args.proposal_path), execute=args.execute, allow_move=args.allow_move,
            idempotency_key=args.idempotency_key, bridge_url=args.bridge_url, bridge_token=args.bridge_token,
        )
    else:
        code, result = organize_undo(
            args.snapshot_id, force=args.force, bridge_url=args.bridge_url, bridge_token=args.bridge_token,
        )
    if args.json:
        _emit(result, as_json=True, text_fallback="")
        return code

    stream = sys.stderr if code else sys.stdout
    if result["error"]:
        print(f"Error: {result['error']}", file=stream)
    if args.organize_cmd == "undo":
        print(f"Restored: {result['restoredCount']}, conflicts: {result['conflicts']}", file=stream)
    elif not code:
        if args.execute:
            print(f"snapshotId: {result['snapshotId']} (applied {result['appliedCount']})")
            for warning in result["warnings"]:
                print(f"Warning: {warning}", file=sys.stderr)
            print(f"zotbatch organize undo {result['snapshotId']}")
        else:
            print(f"Dry run (skipped {result['skippedCount']}). Review before using --execute.")
            print(json.dumps(result["operations"], ensure_ascii=False, indent=2))
    return code


def _cmd_organize_plan(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.proposals_json).read_text(encoding="utf-8"))
    prop_list = raw.get("proposals", raw) if isinstance(raw, dict) else raw
    proposals = [OrganizeProposal.from_dict(p) for p in prop_list]
    snap = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout).fetch_library_snapshot(
        include_annotations=False
    )
    plan = build_organize_plan(snap, proposals, allow_move=args.allow_move)
    plan_dict = plan.to_dict()

    if args.output:
        write_json(Path(args.output), plan_dict)
    if args.markdown:
        md_path = Path(args.markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_organize_plan_markdown(plan), encoding="utf-8")

    _emit(plan_dict, as_json=args.json, text_fallback=render_organize_plan_markdown(plan))
    s = plan.summary()
    return 2 if (s["blocked_requires_allow_move"] > 0 or s["missing_item"] > 0) else 0


def _cmd_kb_sync(args: argparse.Namespace) -> int:
    # Progressive disclosure: kb sync fetches PDF annotations on demand per PDF attachment
    snap = ZoteroLocalClient(base_url=args.zotero_url, timeout=args.timeout).fetch_library_snapshot(
        include_annotations=not args.no_annotations
    )
    state_dir = Path(args.state_dir) if args.state_dir else None
    res = sync_kb_vault(snap, Path(args.vault_dir), state_dir=state_dir)
    text = (
        f"Synced KB vault: {res['vault_dir']} (state_dir={res['state_dir']})\n"
        f"- Cards written: {res['cards_written']} | Topics: {res['topics_written']}\n"
        f"- Validation ok: {res['validation']['ok']} "
        f"(errors={res['validation']['error_count']}, hints={res['validation']['hint_count']})"
    )
    _emit(res, as_json=args.json, text_fallback=text)
    return 0 if res["validation"]["ok"] else 2


def _cmd_kb_overview(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    res = kb_overview(Path(args.vault_dir), state_dir=state_dir)
    text = (
        f"KB Overview ({res['vault_dir']}): {res['total_papers']} paper(s), "
        f"{len(res['collections'])} collection(s), needs_pdf={res['needs_pdf_count']}"
    )
    _emit(res, as_json=args.json, text_fallback=text)
    return 0


def _cmd_kb_query(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    res = kb_search(Path(args.vault_dir), args.query, state_dir=state_dir, limit=args.limit)
    lines = [f"KB search ({res['match_mode']}): {res['count']} hit(s) for {args.query!r}"]
    for h in res["hits"]:
        lines.append(f"  - [{h['item_id']} | {h['citekey']}] ({h['year'] or 'n.d.'}) {h['title']}")
    _emit(res, as_json=args.json, text_fallback="\n".join(lines))
    return 0


def _cmd_kb_read(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    res = kb_read(Path(args.vault_dir), args.identifier, state_dir=state_dir, section=args.section)
    _emit(res, as_json=args.json, text_fallback=res["content"])
    return 0


def _cmd_kb_validate(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    res = validate_vault(Path(args.vault_dir), state_dir=state_dir)
    text = f"Vault validation ok={res['ok']} (errors={res['error_count']}, hints={res['hint_count']})"
    _emit(res, as_json=args.json, text_fallback=text)
    return 0 if res["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zotbatch",
        description="Agent-first batch PDF importer and Zotero 7+ knowledge bridge (CLI + Bridge + MCP).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # Offline parsing of user-exported CNKI/Wanfang bibliography files.
    p_cn = sub.add_parser("cn", help="Parse local CNKI/Wanfang bibliography exports")
    cn_sub = p_cn.add_subparsers(dest="cn_cmd", required=True)
    p_cn_import = cn_sub.add_parser("import", help="Write candidates JSON without Zotero import")
    p_cn_import.add_argument("--source", choices=["cnki", "wanfang"], required=True)
    p_cn_import.add_argument("--file", required=True, help="Local .ris or .txt export")
    p_cn_import.add_argument("--out", required=True, help="Output candidates JSON path")
    p_cn_import.set_defaults(func=_cmd_cn_import)

    # status
    p_status = sub.add_parser("status", help="Check Zotero Local API, Connector, and Bridge health")
    p_status.add_argument("--zotero-url", default=None)
    p_status.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30 or ZOTBATCH_ZOTERO_TIMEOUT)")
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

    # watch
    p_watch = sub.add_parser("watch", help="Poll a folder for new PDFs (queue only by default)")
    p_watch.add_argument("--dir", required=True, help="Folder to watch recursively")
    p_watch.add_argument("--interval", type=float, default=5.0, help="Poll interval in seconds")
    p_watch.add_argument("--state", default=None, help="JSONL state path")
    p_watch.add_argument("--once", action="store_true", help="Run one poll and exit")
    p_watch.add_argument("--execute", action="store_true", help="Run queued PDFs through the offline run pipeline")
    p_watch.set_defaults(func=_cmd_watch)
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
    p_plan.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_plan.add_argument("-o", "--output", default=None, help="Write plan JSON to path")
    p_plan.add_argument("--markdown", default=None, help="Also write Markdown preview table to path")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    p_plan.set_defaults(func=_cmd_plan)

    # import
    p_web = sub.add_parser("web", help="Review an ImportPlan in a local browser")
    p_web.add_argument("--plan", required=True, help="Input JSON from zotbatch plan")
    p_web.add_argument("--host", default="127.0.0.1", help="Loopback only: 127.0.0.1")
    p_web.add_argument("--port", type=int, default=0, help="Local port (0 chooses a free port)")
    p_web.set_defaults(func=_cmd_web)

    p_imp = sub.add_parser("import", help="Execute an ImportPlan JSON against Zotero")
    p_imp.add_argument("plan_json", help="Input plan JSON from `zotbatch plan`")
    p_imp.add_argument("--backend", choices=["bridge", "connector", "bibtex"], default="bridge")
    p_imp.add_argument("--dry-run", action="store_true", help="Simulate without writing to Zotero")
    p_imp.add_argument("--include-review", action="store_true", help="Also import items marked needs_review")
    p_imp.add_argument("--checkpoint", default=None, help="JSONL checkpoint file path")
    p_imp.add_argument("--resume", action="store_true", help="Skip items already marked created in checkpoint")
    p_imp.add_argument("--bibtex-dir", default=None, help="Output directory when --backend bibtex")
    p_imp.add_argument(
        "--recognize",
        action="store_true",
        help="(connector) Upload PDFs as standalone attachments and let Zotero auto-recognize metadata; unrecognized rows are reported as needs_review",
    )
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
    p_run.add_argument(
        "--recognize",
        action="store_true",
        help="(connector) Upload PDFs as standalone attachments and let Zotero auto-recognize metadata; unrecognized rows are reported as needs_review",
    )
    p_run.add_argument("--zotero-url", default=None)
    p_run.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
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

    # library (M1 read-only inspection & health)
    p_lib = sub.add_parser("library", help="Read-only Zotero library inspection and taxonomy health")
    lib_sub = p_lib.add_subparsers(dest="library_cmd", required=True)

    p_lib_cols = lib_sub.add_parser("collections", help="List nested Zotero collections")
    p_lib_cols.add_argument("--zotero-url", default=None)
    p_lib_cols.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_lib_cols.add_argument("--json", action="store_true")
    p_lib_cols.set_defaults(func=_cmd_library_collections)

    p_lib_list = lib_sub.add_parser("list", help="Query Zotero library items and attachments")
    p_lib_list.add_argument("--query", default=None)
    p_lib_list.add_argument("--collection", default=None)
    p_lib_list.add_argument("--tag", default=None)
    p_lib_list.add_argument("--item-type", default=None)
    p_lib_list.add_argument("--limit", type=int, default=50)
    p_lib_list.add_argument("--with-annotations", action="store_true", help="Also fetch PDF annotations on demand")
    p_lib_list.add_argument("--zotero-url", default=None)
    p_lib_list.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_lib_list.add_argument("--json", action="store_true")
    p_lib_list.set_defaults(func=_cmd_library_list)

    p_lib_health = lib_sub.add_parser("health", help="Read-only taxonomy health report (skips PDF annotations)")
    p_lib_health.add_argument("--zotero-url", default=None)
    p_lib_health.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_lib_health.add_argument("--json", action="store_true")
    p_lib_health.set_defaults(func=_cmd_library_health)

    # search (M1 multi-source discovery)
    p_search = sub.add_parser("search", help="Search OpenAlex, CrossRef, and arXiv with strict dedup")
    p_search.add_argument("query", help="Search keywords or title")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--year-from", type=int, default=None)
    p_search.add_argument("--sources", default="openalex,crossref,arxiv")
    p_search.add_argument("-o", "--output", default=None)
    p_search.add_argument("--json", action="store_true")
    p_search.set_defaults(func=_cmd_search)

    # fetch (M1 OA waterfall + Option A paywall tagging; dry-run by default)
    p_fetch = sub.add_parser("fetch", help="Resolve DOIs/arXiv/titles, fetch legal OA PDFs, and plan/import (dry-run default)")
    p_fetch.add_argument("inputs", nargs="*", help="DOIs, arXiv IDs, PMIDs, or paper titles")
    p_fetch.add_argument("--from-file", default=None, help="JSON output from `zotbatch search -o`")
    p_fetch.add_argument("--execute", action="store_true", help="Download OA PDFs and execute backend import")
    p_fetch.add_argument("--backend", choices=["bridge", "connector", "bibtex"], default="connector")
    p_fetch.add_argument("--mode", choices=["stored", "linked"], default="stored")
    p_fetch.add_argument("--root-collection", default=None)
    p_fetch.add_argument("--download-dir", default=None)
    p_fetch.add_argument("--work-dir", default=None)
    p_fetch.add_argument("--bibtex-dir", default=None)
    p_fetch.add_argument(
        "--recognize",
        action="store_true",
        help="(connector) Upload PDFs as standalone attachments and let Zotero auto-recognize metadata; unrecognized rows are reported as needs_review",
    )
    p_fetch.add_argument("--batch-id", default=None)
    p_fetch.add_argument("--allow-pdf-hook", action="store_true", help="Explicit opt-in for allowlisted ZOTBATCH_PDF_HOOK")
    p_fetch.add_argument("--no-zotero-check", action="store_true")
    p_fetch.add_argument("--zotero-url", default=None)
    p_fetch.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_fetch.add_argument("--bridge-url", default=None)
    p_fetch.add_argument("--bridge-token", default=None)
    p_fetch.add_argument("-o", "--output", default=None)
    p_fetch.add_argument("--json", action="store_true")
    p_fetch.set_defaults(func=_cmd_fetch)

    p_org = sub.add_parser("organize", help="Plan, apply or undo Zotero collection changes")
    org_sub = p_org.add_subparsers(dest="organize_cmd", required=True)
    p_org_plan = org_sub.add_parser("plan", help="Validate taxonomy proposals and render read-only diff")
    p_org_plan.add_argument("proposals_json", help="JSON file containing taxonomy proposals")
    p_org_plan.add_argument("--allow-move", action="store_true", help="Allow collection/tag removals in the diff plan")
    p_org_plan.add_argument("--zotero-url", default=None)
    p_org_plan.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_org_plan.add_argument("-o", "--output", default=None)
    p_org_plan.add_argument("--markdown", default=None)
    p_org_plan.add_argument("--json", action="store_true")
    p_org_plan.set_defaults(func=_cmd_organize_plan)

    p_apply = org_sub.add_parser("apply", help="Preview collection changes locally or execute via Bridge")
    p_apply.add_argument("proposal_path", help="Original proposal JSON file, not the plan output")
    p_apply.add_argument("--execute", action="store_true", help="Write after user confirmation (default: dry-run)")
    p_apply.add_argument("--allow-move", action="store_true", help="Permit collection removals, even in preview")
    p_apply.add_argument("--idempotency-key", help="Override the SHA-256 of the normalized operations and move policy")
    p_undo = org_sub.add_parser("undo", help="Restore a Bridge snapshot immediately (no dry-run)")
    p_undo.add_argument("snapshot_id", help="In-memory snapshotId from organize apply --execute")
    p_undo.add_argument("--force", action="store_true", help="Overwrite intervening collection changes")
    for command in (p_apply, p_undo):
        command.add_argument("--bridge-url")
        command.add_argument("--bridge-token")
        command.add_argument("--json", action="store_true")
        command.set_defaults(func=_cmd_organize_write)

    # kb (M1 Obsidian-compatible vault & FTS5 trigram index)
    p_kb = sub.add_parser("kb", help="Obsidian-compatible Markdown knowledge base projection & FTS5 search")
    kb_sub = p_kb.add_subparsers(dest="kb_cmd", required=True)

    p_kb_sync = kb_sub.add_parser("sync", help="Project Zotero library into Obsidian Vault + FTS5 trigram index")
    p_kb_sync.add_argument("vault_dir", help="Target Obsidian vault directory")
    p_kb_sync.add_argument("--state-dir", default=None, help="Independent state dir (default: <vault>/../.zotbatch-kb)")
    p_kb_sync.add_argument("--no-annotations", action="store_true", help="Skip per-attachment PDF annotation fetch")
    p_kb_sync.add_argument("--zotero-url", default=None)
    p_kb_sync.add_argument("--timeout", type=float, default=None, help="Zotero Local API timeout in seconds (default 30)")
    p_kb_sync.add_argument("--json", action="store_true")
    p_kb_sync.set_defaults(func=_cmd_kb_sync)

    p_kb_ov = kb_sub.add_parser("overview", help="L1 progressive disclosure: vault summary")
    p_kb_ov.add_argument("vault_dir")
    p_kb_ov.add_argument("--state-dir", default=None)
    p_kb_ov.add_argument("--json", action="store_true")
    p_kb_ov.set_defaults(func=_cmd_kb_overview)

    p_kb_q = kb_sub.add_parser("query", help="L2 progressive disclosure: FTS5 trigram / short-CJK LIKE search")
    p_kb_q.add_argument("vault_dir")
    p_kb_q.add_argument("query")
    p_kb_q.add_argument("--state-dir", default=None)
    p_kb_q.add_argument("--limit", type=int, default=10)
    p_kb_q.add_argument("--json", action="store_true")
    p_kb_q.set_defaults(func=_cmd_kb_query)

    p_kb_r = kb_sub.add_parser("read", help="L3 progressive disclosure: read a card by Item Key or Citekey alias")
    p_kb_r.add_argument("vault_dir")
    p_kb_r.add_argument("identifier", help="Zotero Item Key or any historical Citekey alias")
    p_kb_r.add_argument("--state-dir", default=None)
    p_kb_r.add_argument("--section", choices=["all", "managed", "notes"], default="all")
    p_kb_r.add_argument("--json", action="store_true")
    p_kb_r.set_defaults(func=_cmd_kb_read)

    p_kb_v = kb_sub.add_parser("validate", help="Audit MOC/managed broken links and vault state isolation")
    p_kb_v.add_argument("vault_dir")
    p_kb_v.add_argument("--state-dir", default=None)
    p_kb_v.add_argument("--json", action="store_true")
    p_kb_v.set_defaults(func=_cmd_kb_validate)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Start pure-Python stdio MCP server for AI agents")
    p_mcp.set_defaults(func=lambda _args: serve_stdio())

    return parser


def _configure_stream_encoding() -> None:
    """管道/重定向输出统一按 UTF-8，避免 locale 编码（Windows 中文为 GBK）崩溃。

    真实触发：``zotbatch library health --json > out.json``。stdout 非终端时 Python
    退回系统 locale 编码，条目标题里若含该编码无法表示的字符（如 U+F8FF）就会抛
    UnicodeEncodeError。终端（isatty）保持原样，不影响交互式显示。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        isatty = getattr(stream, "isatty", None)
        if reconfigure is None or isatty is None or isatty():
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _configure_stream_encoding()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ZoteroLocalAPIError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {"error": f"{type(exc).__name__}: {exc}", "diagnostics": exc.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        if getattr(args, "json", False):
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
