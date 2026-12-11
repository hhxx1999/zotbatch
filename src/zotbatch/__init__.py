"""zotbatch: Agent-first batch PDF importer and Zotero 7+ knowledge bridge."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

try:
    __version__ = _pkg_version("zotbatch")
except PackageNotFoundError:  # pragma: no cover - editable / uninstalled source tree
    __version__ = "0.2.0"

__all__ = ["__version__"]
