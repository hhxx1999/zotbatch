#!/usr/bin/env python3
"""Build and validate dist/zotbatch-bridge.xpi from zotero-bridge/.

Packaging is deterministic: zip entries get a fixed timestamp, fixed permissions and a
fixed compression level, so rebuilding the same source yields the same bytes. That is
what makes a published `sha256` fingerprint actually verifiable by a user.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import zipfile
from pathlib import Path

REQUIRED_FILES = ("manifest.json", "bootstrap.js", "bridge-server.js", "LICENSE")
PACKAGE_DIRECTORIES = ("preflight",)

_FIXED_DATE = (1980, 1, 1, 0, 0, 0)
_FIXED_ATTR = 0o100644 << 16
_COMPRESS_LEVEL = 9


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
        if ch == "/":
            previous = next((char for char in reversed(source[:i]) if not char.isspace()), "")
            if previous in "=(:,[!&|?{;":
                # Skip JavaScript regex literals, including escaped slashes and character classes.
                j = i + 1
                in_class = False
                while j < n:
                    if source[j] == "\\":
                        j += 2
                        continue
                    if source[j] == "[":
                        in_class = True
                    elif source[j] == "]":
                        in_class = False
                    elif source[j] == "/" and not in_class:
                        j += 1
                        while j < n and source[j].isalpha():
                            j += 1
                        break
                    j += 1
                i = j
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


def _package_files(src_dir: Path) -> list[str]:
    """Return the explicit root files plus recursively listed plugin modules."""
    files = list(REQUIRED_FILES)
    for rel_dir in PACKAGE_DIRECTORIES:
        directory = src_dir / rel_dir
        if not directory.is_dir():
            raise FileNotFoundError(f"Missing required plugin directory: {directory}")
        files.extend(
            path.relative_to(src_dir).as_posix()
            for path in directory.rglob("*")
            if path.is_file() and not path.is_symlink()
        )
    return sorted(files)


def build_xpi(repo_root: Path | None = None, output_path: Path | None = None) -> Path:
    root = repo_root or Path(__file__).resolve().parent.parent
    src_dir = root / "zotero-bridge"
    out = output_path or (root / "dist" / "zotbatch-bridge.xpi")
    out.parent.mkdir(parents=True, exist_ok=True)

    package_files = _package_files(src_dir)
    for rel in package_files:
        f = src_dir / rel
        if not f.is_file():
            raise FileNotFoundError(f"Missing required plugin file: {f}")

    manifest = json.loads((src_dir / "manifest.json").read_text(encoding="utf-8"))
    zotero_app = (manifest.get("applications") or {}).get("zotero") or {}
    if not zotero_app.get("id") or not zotero_app.get("strict_min_version"):
        raise ValueError("manifest.json missing applications.zotero.id or strict_min_version")

    for js_file in package_files:
        if js_file.endswith(".js"):
            _check_balanced_braces((src_dir / js_file).read_text(encoding="utf-8"), js_file)

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=_COMPRESS_LEVEL) as zf:
        for rel in package_files:
            info = zipfile.ZipInfo(rel, date_time=_FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0
            info.external_attr = _FIXED_ATTR
            zf.writestr(
                info,
                # 2026-12-10：Windows + core.autocrlf=true 时，工作树是 CRLF、仓库 blob 是 LF，
                #   直接打工作树会让「同一 commit 在不同机器上产出不同 sha256」。先归一化成 LF 再打。
                (src_dir / rel).read_bytes().replace(b"\r\n", b"\n"),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=_COMPRESS_LEVEL,
            )

    return out


def fingerprint(xpi: Path) -> dict[str, object]:
    data = xpi.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def verify_reproducible(repo_root: Path | None = None) -> dict[str, object]:
    """Rebuild twice in a temp dir and report whether the bytes match."""
    with tempfile.TemporaryDirectory() as tmp:
        first = fingerprint(build_xpi(repo_root=repo_root, output_path=Path(tmp) / "a.xpi"))
        second = fingerprint(build_xpi(repo_root=repo_root, output_path=Path(tmp) / "b.xpi"))
    first["reproducible"] = first["sha256"] == second["sha256"]
    return first


def main() -> int:
    xpi = build_xpi()
    fp = fingerprint(xpi)
    print(f"Built XPI: {xpi} | {fp['bytes']} B | sha256={fp['sha256']}")
    print(f"Reproducible: {verify_reproducible()['reproducible']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
