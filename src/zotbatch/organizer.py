"""Read-only Declarative Taxonomy Diff planner for Zotero organization (M1).

M1 Contract Invariant:
- This module is STRICTLY READ-ONLY. It produces a reviewable OrganizePlan Diff only.
- `organize apply` and `organize undo` are deliberately absent in M1 and deferred to M2.
- Default policy is additive-only (`allow_move=False`): proposals that remove existing
  collections or tags are explicitly flagged `blocked_requires_allow_move`.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from zotbatch.models import SCHEMA_VERSION, utc_now_iso
from zotbatch.zotero_local import ZoteroLibrarySnapshot

OrganizeItemStatus = Literal[
    "planned_additive",
    "planned_move",
    "noop",
    "blocked_requires_allow_move",
    "missing_item",
]


@dataclass
class OrganizeProposal:
    """Desired taxonomy delta for a single Zotero bibliographic item."""

    item_key: str
    add_collections: list[list[str]] = field(default_factory=list)
    remove_collections: list[list[str]] = field(default_factory=list)
    add_tags: list[str] = field(default_factory=list)
    remove_tags: list[str] = field(default_factory=list)
    rationale: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OrganizeProposal:
        def _norm_cols(raw: Any) -> list[list[str]]:
            out: list[list[str]] = []
            for entry in raw or []:
                if isinstance(entry, str):
                    segs = [s.strip() for s in entry.replace("\\", "/").split("/") if s.strip()]
                    if segs:
                        out.append(segs)
                elif isinstance(entry, list):
                    segs = [str(s).strip() for s in entry if str(s).strip()]
                    if segs:
                        out.append(segs)
            return out

        return cls(
            item_key=str(data["item_key"]).strip(),
            add_collections=_norm_cols(data.get("add_collections")),
            remove_collections=_norm_cols(data.get("remove_collections")),
            add_tags=[str(t).strip() for t in (data.get("add_tags") or []) if str(t).strip()],
            remove_tags=[str(t).strip() for t in (data.get("remove_tags") or []) if str(t).strip()],
            rationale=str(data.get("rationale") or "").strip(),
        )


@dataclass
class OrganizeDiffEntry:
    """Validated per-item Diff entry in an OrganizePlan."""

    item_key: str
    title: str
    status: OrganizeItemStatus
    current_collections: list[list[str]]
    current_tags: list[str]
    add_collections: list[list[str]]
    remove_collections: list[list[str]]
    add_tags: list[str]
    remove_tags: list[str]
    rationale: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OrganizePlan:
    """Read-only Declarative Taxonomy Diff produced by `zotbatch organize plan`."""

    plan_id: str
    created_at: str
    allow_move: bool
    executable_in_m1: bool = False
    note: str = "Read-only Declarative Taxonomy Diff (M1). Apply/undo write endpoints arrive in M2."
    entries: list[OrganizeDiffEntry] = field(default_factory=list)
    schema_version: str = SCHEMA_VERSION

    def summary(self) -> dict[str, int]:
        counts = {
            "total": len(self.entries),
            "planned_additive": 0,
            "planned_move": 0,
            "noop": 0,
            "blocked_requires_allow_move": 0,
            "missing_item": 0,
        }
        for e in self.entries:
            counts[e.status] = counts.get(e.status, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "created_at": self.created_at,
            "allow_move": self.allow_move,
            "executable_in_m1": self.executable_in_m1,
            "note": self.note,
            "summary": self.summary(),
            "entries": [e.to_dict() for e in self.entries],
        }


def build_organize_plan(
    snapshot: ZoteroLibrarySnapshot,
    proposals: list[OrganizeProposal],
    *,
    allow_move: bool = False,
    plan_id: str | None = None,
) -> OrganizePlan:
    """Validate taxonomy proposals against current Zotero snapshot without mutating Zotero."""
    items_by_key = {item.key: item for item in snapshot.items if item.key}
    entries: list[OrganizeDiffEntry] = []

    for prop in proposals:
        item = items_by_key.get(prop.item_key)
        if item is None:
            entries.append(
                OrganizeDiffEntry(
                    item_key=prop.item_key,
                    title="",
                    status="missing_item",
                    current_collections=[],
                    current_tags=[],
                    add_collections=prop.add_collections,
                    remove_collections=prop.remove_collections,
                    add_tags=prop.add_tags,
                    remove_tags=prop.remove_tags,
                    rationale=prop.rationale,
                    reason=f"Item key '{prop.item_key}' was not found in Zotero snapshot.",
                )
            )
            continue

        cur_col_set = {"/".join(p) for p in item.collection_paths}
        cur_tag_set = set(item.tags)

        eff_add_cols = [c for c in prop.add_collections if "/".join(c) not in cur_col_set]
        eff_rem_cols = [c for c in prop.remove_collections if "/".join(c) in cur_col_set]
        eff_add_tags = [t for t in prop.add_tags if t not in cur_tag_set]
        eff_rem_tags = [t for t in prop.remove_tags if t in cur_tag_set]

        has_removal = bool(eff_rem_cols or eff_rem_tags)
        has_addition = bool(eff_add_cols or eff_add_tags)

        if not has_removal and not has_addition:
            status: OrganizeItemStatus = "noop"
            reason = "Item already satisfies proposed collections and tags."
        elif has_removal and not allow_move:
            status = "blocked_requires_allow_move"
            reason = (
                "Removal of existing collections/tags is blocked under default additive-only policy. "
                "Re-run with --allow-move to include destructive moves in the diff."
            )
        elif has_removal:
            status = "planned_move"
            reason = "Includes collection/tag removal (--allow-move enabled; read-only diff in M1)."
        else:
            status = "planned_additive"
            reason = "Non-destructive additive classification diff (read-only in M1)."

        entries.append(
            OrganizeDiffEntry(
                item_key=item.key,
                title=item.title,
                status=status,
                current_collections=[list(p) for p in item.collection_paths],
                current_tags=list(item.tags),
                add_collections=eff_add_cols,
                remove_collections=eff_rem_cols,
                add_tags=eff_add_tags,
                remove_tags=eff_rem_tags,
                rationale=prop.rationale,
                reason=reason,
            )
        )

    return OrganizePlan(
        plan_id=plan_id or uuid.uuid4().hex[:10],
        created_at=utc_now_iso(),
        allow_move=allow_move,
        entries=entries,
    )


def render_organize_plan_markdown(plan: OrganizePlan) -> str:
    """Render a human-readable Markdown Taxonomy Diff table."""
    s = plan.summary()
    lines = [
        f"# ZotBatch Organize Diff Plan (`{plan.plan_id}`)",
        "",
        f"- **Created at**: `{plan.created_at}`",
        f"- **Policy**: `{'allow_move' if plan.allow_move else 'additive_only (default)'}`",
        f"- **Executable in M1**: `{plan.executable_in_m1}` ({plan.note})",
        f"- **Summary**: total={s['total']}, planned_additive={s['planned_additive']}, "
        f"planned_move={s['planned_move']}, blocked={s['blocked_requires_allow_move']}, "
        f"noop={s['noop']}, missing={s['missing_item']}",
        "",
        "| Item Key | Status | +Collections | -Collections | +Tags | -Tags | Reason |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for e in plan.entries:
        ac = ", ".join("/".join(c) for c in e.add_collections) or "-"
        rc = ", ".join("/".join(c) for c in e.remove_collections) or "-"
        at = ", ".join(e.add_tags) or "-"
        rt = ", ".join(e.remove_tags) or "-"
        lines.append(f"| `{e.item_key}` | `{e.status}` | {ac} | {rc} | {at} | {rt} | {e.reason} |")
    return "\n".join(lines) + "\n"
