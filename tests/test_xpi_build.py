"""Tests for packaging and validating dist/zotbatch-bridge.xpi."""

from __future__ import annotations

import json
import re
import shutil
import zipfile
from pathlib import Path

from scripts.build_xpi import build_xpi, verify_reproducible


def test_build_xpi_creates_valid_zotero_7_8_archive(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    out_xpi = tmp_path / "zotbatch-bridge.xpi"
    built = build_xpi(repo_root=repo_root, output_path=out_xpi)
    assert built.is_file()

    with zipfile.ZipFile(built, "r") as zf:
        names = set(zf.namelist())
        assert names == {
            "manifest.json", "bootstrap.js", "bridge-server.js", "LICENSE",
            "preflight/core.js", "preflight/ui.js",
        }
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        z_app = manifest["applications"]["zotero"]
        assert z_app["strict_min_version"] == "7.0"
        # 2026-12-09 宿主决定：不设上界（"8.*" 会在 Zotero 8.1 起自动禁用插件）
        # 2026-12-10 真机装不上：Zotero 10.0.10 拒绝 strict_max_version="*"（不是合法版本号）；
        #   官方要求 x.x.*（docs/support/dev/zotero_7_for_developers）。改 10.*，与实测版本对齐。
        assert z_app["strict_max_version"] == "10.*"
        # 2026-12-10 真机日志：Zotero 10 要求 update_url 必填，缺了直接判 manifest 无效
        assert z_app["update_url"].startswith("https://"), "applications.zotero.update_url 必填"
        server_js = zf.read("bridge-server.js").decode("utf-8")
        # Security invariant: strictly loopback-only socket binding
        assert re.search(r"sock\.init\(\s*\w+\s*,\s*true\s*,\s*-1\s*\)", server_js), "bridge 必须只绑 loopback（init 第二参 true）"
        assert "Zotero.Attachments.linkFromFile" in server_js
        assert "Zotero.Attachments.importFromFile" in server_js


def test_build_xpi_recursively_packages_modules_with_normalized_metadata(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parent.parent
    test_root = tmp_path / "repo"
    test_root.mkdir()
    shutil.copytree(source_root / "zotero-bridge", test_root / "zotero-bridge")
    nested = test_root / "zotero-bridge" / "preflight" / "nested" / "extra.js"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"// one\r\nconst answer = 42;\r\n")

    first = build_xpi(repo_root=test_root, output_path=tmp_path / "first.xpi")
    second = build_xpi(repo_root=test_root, output_path=tmp_path / "second.xpi")
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        info = archive.getinfo("preflight/nested/extra.js")
        assert archive.read(info) == b"// one\nconst answer = 42;\n"
        assert info.date_time == (1980, 1, 1, 0, 0, 0)
        assert info.external_attr >> 16 == 0o100644


def test_verify_reproducible_still_reports_identical_rebuilds() -> None:
    result = verify_reproducible(repo_root=Path(__file__).resolve().parent.parent)
    assert result["reproducible"] is True
