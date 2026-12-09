"""Structured JSON, Markdown, and CSV audit report generators."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from zotbatch.models import ImportPlan, ImportRunReport


def render_plan_markdown(plan: ImportPlan) -> str:
    """Render a human-readable Markdown preview of an ImportPlan."""
    s = plan.summary()
    lines = [
        f"# ZotBatch Import Plan (`{plan.batch_id}`)",
        "",
        f"- **Created at**: `{plan.created_at}`",
        f"- **Root directory**: `{plan.root_dir}`",
        f"- **Attachment mode**: `{plan.attachment_mode}`",
        f"- **Zotero library dedup checked**: `{plan.zotero_checked}` "
        f"({plan.zotero_indexed_items} items compared,"
        f"{'truncated' if plan.zotero_index_truncated else 'complete'})",
        f"- **Summary**: total={s['total']}, create={s['create']}, "
        f"skip_duplicate={s['skip_duplicate']}, needs_review={s['needs_review']}, failed={s['failed']}",
        "",
        "| Item ID | Action | Confidence | Source | Collection | Title | Reason |",
        "| :--- | :--- | :---: | :--- | :--- | :--- | :--- |",
    ]
    if plan.dedup_warnings:
        lines += ["", "> **Deduplication warning**", ""]
        lines += [f"> - {warning}" for warning in plan.dedup_warnings]
        lines += [""]
    for item in plan.items:
        coll = " / ".join(item.collection_path) if item.collection_path else "(root)"
        title = item.metadata.title.replace("|", "\\|")[:70]
        reason = item.reason.replace("|", "\\|")[:90]
        lines.append(
            f"| `{item.item_id}` | `{item.action}` | {item.metadata.confidence:.2f} | "
            f"`{item.metadata.source}` | {coll} | {title} | {reason} |"
        )
    return "\n".join(lines) + "\n"


def render_report_markdown(report: ImportRunReport) -> str:
    """Render a human-readable Markdown audit report of an ImportRunReport."""
    s = report.summary()
    lines = [
        f"# ZotBatch Import Report (`{report.batch_id}`)",
        "",
        f"- **Backend**: `{report.backend}`",
        f"- **Dry run**: `{report.dry_run}`",
        f"- **Attachment mode**: `{report.attachment_mode}`",
        f"- **Batch rollback tag**: `{report.batch_tag}`",
        f"- **Window**: `{report.started_at}` -> `{report.finished_at}`",
        f"- **Summary**: total={s['total']}, created={s['created']}, skipped={s['skipped']}, "
        f"needs_review={s['needs_review']}, failed={s['failed']}, dry_run={s['dry_run']}",
    ]
    if report.artifacts:
        lines.append("- **Artifacts**:")
        for k, v in report.artifacts.items():
            lines.append(f"  - `{k}`: `{v}`")

    lines.extend(
        [
            "",
            "| Item ID | Status | Collection | Zotero Key | Title | Note / Error |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for r in report.results:
        coll = " / ".join(r.collection_path) if r.collection_path else "(root)"
        zkey = r.zotero_item_key or "-"
        title = r.title.replace("|", "\\|")[:70]
        note = (r.error or r.reason).replace("|", "\\|")[:90]
        lines.append(f"| `{r.item_id}` | `{r.status}` | {coll} | `{zkey}` | {title} | {note} |")

    return "\n".join(lines) + "\n"


def render_report_csv(report: ImportRunReport) -> str:
    """Render CSV audit report for spreadsheet filtering."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "item_id",
            "status",
            "backend",
            "attachment_mode",
            "collection_path",
            "zotero_item_key",
            "zotero_attachment_key",
            "title",
            "file_path",
            "reason",
            "error",
        ]
    )
    for r in report.results:
        writer.writerow(
            [
                r.item_id,
                r.status,
                r.backend,
                r.attachment_mode,
                "/".join(r.collection_path),
                r.zotero_item_key or "",
                r.zotero_attachment_key or "",
                r.title,
                r.file_path,
                r.reason,
                r.error or "",
            ]
        )
    return buf.getvalue()


def write_json(path: Path, data: object) -> None:
    """Write deterministic UTF-8 JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
