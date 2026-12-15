"""Bridge URL discovery and token precedence."""

import json
from pathlib import Path

import pytest

from zotbatch.importers.bridge import BridgeImporter, discover_bridge_port


@pytest.fixture
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ZOTBATCH_BRIDGE_URL", raising=False)
    monkeypatch.delenv("ZOTBATCH_BRIDGE_TOKEN", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".zotbatch" / "bridge-token.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"token": "file-token", "port": 23121}), encoding="utf-8")
    return path


def test_bridge_uses_bound_port(token_file: Path) -> None:
    assert discover_bridge_port() == 23121
    assert BridgeImporter().base_url == "http://127.0.0.1:23121"
    custom = token_file.with_name("custom.json")
    custom.write_text('{"port": 23122, "token": " custom "}', encoding="utf-8")
    bridge = BridgeImporter(token_file=custom)
    assert bridge.base_url == "http://127.0.0.1:23122"
    assert bridge.token == "custom"


def test_bridge_url_and_token_precedence(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOTBATCH_BRIDGE_TOKEN", " env-token ")
    assert BridgeImporter(token_file=token_file).base_url == "http://127.0.0.1:23121"
    monkeypatch.setenv("ZOTBATCH_BRIDGE_URL", "http://localhost:23456/")
    env = BridgeImporter(token_file=token_file)
    assert env.base_url == "http://localhost:23456"
    assert env.token == "env-token"
    explicit = BridgeImporter("http://localhost:34567/", token=" direct ", token_file=token_file)
    assert explicit.base_url == "http://localhost:34567"
    assert explicit.token == "direct"


@pytest.mark.parametrize("raw", [
    "{}", "[]", "{", '{"port": "23121"}', '{"port": true}', '{"port": 23121.5}',
    '{"port": 0}', '{"port": -1}', '{"port": 65536}', '{"port": null}',
])
def test_bridge_bad_port_defaults(token_file: Path, raw: str) -> None:
    token_file.write_text(raw, encoding="utf-8")
    assert BridgeImporter(token_file=token_file).base_url == "http://127.0.0.1:23120"


def test_bridge_missing_file_defaults(token_file: Path) -> None:
    assert discover_bridge_port(token_file.with_name("absent.json")) == 23120
