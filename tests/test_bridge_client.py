"""Bridge URL discovery and token precedence."""

import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from zotbatch.importers.bridge import BridgeImporter, discover_bridge_port, discover_bridge_token
from zotbatch.importers.bridge_client import BridgeBusinessError, BridgeClient, BridgeTransportError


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


def test_client_writes(token_file: Path) -> None:
    client = BridgeClient(timeout=8)
    assert client.token == discover_bridge_token() == "file-token"
    item = {"title": "测试"}
    ops = [{"itemKey": "X", "addCollections": [["Lab"]], "removeCollections": []}]
    with patch("urllib.request.urlopen") as send:
        response = send.return_value.__enter__.return_value
        response.status = 201
        response.read.return_value = b'{"ok":true,"itemKey":"X"}'
        assert client.create_item(item)["itemKey"] == "X"
        client.create_item(
            item, collection_path=[["Lab", "Papers"]], needs_pdf=True,
            batch_tag="zotbatch:batch-a", idempotency_key="create-1",
        )
        response.status = 200
        response.read.return_value = b'{"ok":true,"applied":[],"snapshotId":"s"}'
        assert client.organize_apply(ops, allow_move=True, idempotency_key="k")["snapshotId"] == "s"
        client.organize_apply(ops)
        response.read.return_value = b'{"ok":true,"restored":["X"],"conflicts":[]}'
        assert client.organize_undo("s", force=True)["restored"] == ["X"]
        expected = [
            ("/items/create", {"item": item}),
            ("/items/create", {"item": item, "collectionPath": ["Lab", "Papers"], "needsPdf": True,
                               "batchTag": "zotbatch:batch-a", "idempotencyKey": "create-1"}),
            ("/organize/apply", {"operations": ops, "allowMove": True, "idempotencyKey": "k"}),
            ("/organize/apply", {"operations": ops, "allowMove": False}),
            ("/organize/undo", {"snapshotId": "s", "force": True}),
        ]
        for call, (route, body) in zip(send.call_args_list, expected, strict=True):
            req = call.args[0]
            assert req.full_url == "http://127.0.0.1:23121/v1" + route
            assert req.get_method() == "POST"
            assert req.get_header("Authorization") == "Bearer file-token"
            assert call.kwargs["timeout"] == 8
            assert json.loads(req.data) == body
        with pytest.raises(ValueError, match="single"):
            client.create_item(item, collection_path=[["A"], ["B"]])
        assert send.call_count == 5


@pytest.mark.parametrize("status", [400, 404, 409, 422, 401, 403, 500, 503])
def test_client_http_errors(token_file: Path, status: int) -> None:
    error = urllib.error.HTTPError("http://localhost", status, "mock", MagicMock(), io.BytesIO(b'{"error":"bad"}'))
    business = status in {400, 404, 409, 422}
    with patch("urllib.request.urlopen", side_effect=error), pytest.raises(
        BridgeBusinessError if business else BridgeTransportError, match=str(status)
    ) as exc:
        BridgeClient().organize_undo("s")
    if business:
        assert exc.value.status == status
        assert exc.value.body == {"error": "bad"}


@pytest.mark.parametrize("error", [urllib.error.URLError("down"), TimeoutError(), ConnectionResetError()])
def test_client_connection_error(token_file: Path, error: Exception) -> None:
    with patch("urllib.request.urlopen", side_effect=error), pytest.raises(BridgeTransportError):
        BridgeClient().create_item({"title": "test"})
