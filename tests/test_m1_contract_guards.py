"""Contract guard tests for G6 (version independence, frozen contract sha16, SKILL budget, MCP surface)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from zotbatch import __version__
from zotbatch.mcp_server import TOOL_DEFINITIONS

REPO_ROOT = Path(__file__).resolve().parent.parent
FROZEN_M1_CONTRACT_SHA16 = "bd9604fdb84e3e2a"


def test_g6_version_consistency_and_independent_xpi_version() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.MULTILINE)
    assert m is not None
    py_ver = m.group(1)
    assert py_ver == "0.2.2"
    assert __version__ == py_ver

    manifest = json.loads((REPO_ROOT / "zotero-bridge" / "manifest.json").read_text(encoding="utf-8"))
    # 2026-12-14: package and XPI share 0.2.2 after fixing the v0.2.1 tag/version mismatch; keep in sync with manifest.json
    assert manifest["version"] == "0.2.2"


def test_g6_skill_md_within_byte_budget() -> None:
    skill_md = REPO_ROOT / "skill" / "zotbatch" / "SKILL.md"
    size = len(skill_md.read_bytes())
    assert size <= 6144, f"SKILL.md exceeded 6,144 B hard budget ({size} B)"
    assert (REPO_ROOT / "skill" / "zotbatch" / "references" / "m1-commands.md").is_file()


def test_g6_mcp_tool_surface_backward_compatible_and_no_m2_writes() -> None:
    names = {t["name"] for t in TOOL_DEFINITIONS}
    legacy_5 = {"zotbatch_status", "zotbatch_scan", "zotbatch_plan", "zotbatch_import", "zotbatch_rollback"}
    m1_tools = {
        "zotbatch_library_query",
        "zotbatch_library_health",
        "zotbatch_search",
        "zotbatch_fetch",
        "zotbatch_organize_plan",
        "zotbatch_kb_sync",
        "zotbatch_kb_overview",
        "zotbatch_kb_search",
        "zotbatch_kb_read",
        "zotbatch_kb_validate",
    }
    forbidden_m2 = {"zotbatch_organize_apply", "zotbatch_organize_undo", "zotbatch_items_create"}

    assert legacy_5 <= names
    assert m1_tools <= names
    assert names.isdisjoint(forbidden_m2)


def test_g6_frozen_contract_integrity_sha16() -> None:
    contract_path = REPO_ROOT / "docs" / "contracts" / "m1-verification-contract.json"
    raw = contract_path.read_bytes()
    actual_sha16 = hashlib.sha256(raw).hexdigest()[:16]
    assert actual_sha16 == FROZEN_M1_CONTRACT_SHA16, (
        f"Frozen M1 contract tampered! Expected sha16={FROZEN_M1_CONTRACT_SHA16}, got {actual_sha16}"
    )
    data = json.loads(raw.decode("utf-8"))
    assert data["contract_id"] == "zotbatch-m1-0.1.5-r2"
    assert len(data["gates"]) == 6
