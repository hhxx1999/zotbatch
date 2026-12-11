"""Zero-plugin portable BibTeX + manifest exporter for native Zotero File -> Import."""

from __future__ import annotations

import json
import re
from pathlib import Path

from zotbatch.importers.base import BaseImporter
from zotbatch.models import ImportItemResult, ImportPlan, PlanItem

ITEM_TYPE_TO_BIBTEX = {
    "journalArticle": "article",
    "conferencePaper": "inproceedings",
    "thesis": "phdthesis",
    "report": "techreport",
    "book": "book",
    "bookSection": "incollection",
    "preprint": "misc",
}


def _escape_bibtex(value: str) -> str:
    cleaned = value.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    return re.sub(r"\s+", " ", cleaned).strip()


def _make_citekey(item: PlanItem, seen: set[str]) -> str:
    lead = "paper"
    if item.metadata.authors:
        a = item.metadata.authors[0]
        raw = a.last_name or a.full_name
        ascii_only = re.sub(r"[^A-Za-z0-9]+", "", raw)
        if ascii_only:
            lead = ascii_only.lower()[:16]
    year = item.metadata.year or "nd"
    base = f"{lead}{year}_{item.sha256[:6]}"
    key = base
    n = 2
    while key in seen:
        key = f"{base}_{n}"
        n += 1
    seen.add(key)
    return key


class BibtexImporter(BaseImporter):
    """Export actionable items to a Zotero-importable `.bib` file + companion manifest."""

    backend_name = "bibtex"

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self._entries: list[str] = []
        self._manifest_items: list[dict[str, object]] = []
        self._seen_keys: set[str] = set()

    def import_item(self, item: PlanItem, *, batch_tag: str) -> ImportItemResult:
        entry_type = ITEM_TYPE_TO_BIBTEX.get(item.metadata.item_type, "article")
        citekey = _make_citekey(item, self._seen_keys)

        fields: list[tuple[str, str]] = [("title", f"{{{_escape_bibtex(item.metadata.title)}}}")]
        if item.metadata.authors:
            author_str = " and ".join(
                (f"{a.last_name}, {a.first_name}" if a.last_name and a.first_name else (a.full_name or a.last_name))
                for a in item.metadata.authors
                if a.full_name or a.last_name
            )
            if author_str:
                fields.append(("author", _escape_bibtex(author_str)))
        if item.metadata.year:
            fields.append(("year", _escape_bibtex(item.metadata.year)))
        if item.metadata.publication:
            pub_field = "booktitle" if entry_type == "inproceedings" else (
                "school" if entry_type == "phdthesis" else (
                    "institution" if entry_type == "techreport" else "journal"
                )
            )
            fields.append((pub_field, _escape_bibtex(item.metadata.publication)))
        if item.metadata.volume:
            fields.append(("volume", _escape_bibtex(item.metadata.volume)))
        if item.metadata.issue:
            fields.append(("number", _escape_bibtex(item.metadata.issue)))
        if item.metadata.pages:
            fields.append(("pages", _escape_bibtex(item.metadata.pages)))
        if item.metadata.doi:
            fields.append(("doi", _escape_bibtex(item.metadata.doi)))
        if item.metadata.url:
            fields.append(("url", _escape_bibtex(item.metadata.url)))

        keywords = list(dict.fromkeys([*item.metadata.tags, batch_tag, *item.collection_path]))
        if keywords:
            fields.append(("keywords", _escape_bibtex(", ".join(keywords))))

        if item.file_path:
            abs_pdf = Path(item.file_path).resolve().as_posix()
            fields.append(("file", f"{Path(item.file_path).name}:{abs_pdf}:application/pdf"))

        lines = [f"@{entry_type}{{{citekey},"]
        for k, v in fields:
            lines.append(f"  {k} = {{{v}}},")
        lines.append("}")
        self._entries.append("\n".join(lines))

        self._manifest_items.append(
            {
                "item_id": item.item_id,
                "citekey": citekey,
                "file_path": str(Path(item.file_path).resolve()) if item.file_path else "",
                "collection_path": item.collection_path,
                "attachment_mode": item.attachment_mode,
                "tags": list(item.metadata.tags),
            }
        )

        return ImportItemResult(
            item_id=item.item_id,
            file_path=item.file_path,
            title=item.metadata.title,
            status="created",
            backend=self.backend_name,
            collection_path=list(item.collection_path),
            attachment_mode=item.attachment_mode,
            zotero_item_key=citekey,
            reason="Exported to BibTeX bundle (import via Zotero File -> Import)",
        )

    def finalize(self, plan: ImportPlan, results: list[ImportItemResult], *, dry_run: bool) -> dict[str, str]:
        if dry_run:
            return {}
        self.output_dir.mkdir(parents=True, exist_ok=True)
        bib_path = self.output_dir / f"zotbatch-{plan.batch_id}.bib"
        manifest_path = self.output_dir / f"zotbatch-{plan.batch_id}-manifest.json"
        bib_path.write_text("\n\n".join(self._entries) + ("\n" if self._entries else ""), encoding="utf-8")
        manifest_path.write_text(
            json.dumps(
                {
                    "batch_id": plan.batch_id,
                    "attachment_mode": plan.attachment_mode,
                    "entries": self._manifest_items,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return {
            "bibtex": str(bib_path.resolve()),
            "manifest": str(manifest_path.resolve()),
        }
