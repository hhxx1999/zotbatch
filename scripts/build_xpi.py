#!/usr/bin/env python3
"""Build and validate dist/zotbatch-bridge.xpi from zotero-bridge/."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

REQUIRED_FILES = ("manifest.json", "bootstrap.js", "bridge-server.js", "LICENSE")


def _check_balanced_braces(source: str, filename: str) -> None:
    """Lightweight sanity check that JS files have balanced braces/parens (ignoring comments/strings)."""
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    i = 0
    n = len(source)
    in_str: str | None = None
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue

        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                raise ValueError(f"Unbalanced delimiter '{ch}' in {filename} at offset {i}")
            stack.pop()
        i += 1

    if stack:
        raise ValueError(f"Unclosed delimiters {stack} in {filename}")


def build_xpi(repo_root: Path | None = None, output_path: Path | None = None) -> Path:
    root = repo_root or Path(__file__).resolve().parent.parent
    src_dir = root / "zotero-bridge"
    out = output_path or (root / "dist" / "zotbatch-bridge.xpi")
    out.parent.mkdir(parents=True, exist_ok=True)

    for rel in REQUIRED_FILES:
        f = src_dir / rel
        if not f.is_file():
            raise FileNotFoundError(f"Missing required plugin file: {f}")

    manifest = json.loads((src_dir / "manifest.json").read_text(encoding="utf-8"))
    zotero_app = (manifest.get("applications") or {}).get("zotero") or {}
    if not zotero_app.get("id") or not zotero_app.get("strict_min_version"):
        raise ValueError("manifest.json missing applications.zotero.id or strict_min_version")

    for js_file in ("bootstrap.js", "bridge-server.js"):
        _check_balanced_braces((src_dir / js_file).read_text(encoding="utf-8"), js_file)

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in REQUIRED_FILES:
            zf.write(src_dir / rel, arcname=rel)

    return out


def main() -> int:
    xpi = build_xpi()
    data = xpi.read_bytes()
    sha16 = hashlib.sha256(data).hexdigest()[:16]
    print(f"Built XPI: {xpi} | {len(data)} B | sha16={sha16}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
