"""Exercise the shared CLI and MCP organize flow without a live Bridge."""

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from zotbatch.cli import main
from zotbatch.importers.bridge_client import BridgeClient
from zotbatch.mcp_server import TOOL_DEFINITIONS, handle_rpc_message


@pytest.fixture(autouse=True)
def request_mock(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=AssertionError("unexpected HTTP")))
    mock = Mock(return_value=(200, {"ok": True, "snapshotId": "s1", "applied": [{"itemKey": "X"}]}))
    monkeypatch.setattr(BridgeClient, "_request", mock)
    return mock


@pytest.fixture
def proposal(tmp_path):
    path = tmp_path / "proposal.json"
    path.write_text('{"proposals":[{"item_key":"X","add_collections":["实验/A"]},{"item_key":"Y"}]}', encoding="utf-8")
    return str(path)


def run_cli(capsys, expected, *args):
    assert main(["organize", *args, "--json"]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is (expected == 0)
    assert (result["error"] is None) is (expected == 0)
    return result


def rpc(tool, arguments, *, error=False):
    reply = handle_rpc_message({
        "jsonrpc": "2.0", "id": 42, "method": "tools/call",
        "params": {"name": "zotbatch_organize_" + tool, "arguments": arguments},
    })
    assert reply["result"]["isError"] is error
    return json.loads(reply["result"]["content"][0]["text"])


def test_dry_run_and_mcp(proposal, request_mock, capsys):
    result = run_cli(capsys, 0, "apply", proposal)
    assert result["mode"] == "dry_run" and result["snapshotId"] is None
    assert result["appliedCount"] == 0 and result["applied"] == []
    assert result["skippedCount"] == 1
    assert result["operations"] == [{"itemKey": "X", "addCollections": [["实验", "A"]], "removeCollections": []}]
    assert result == rpc("apply", {"proposal_path": proposal})
    assert not (Path.home() / ".zotbatch").exists()
    request_mock.assert_not_called()


@pytest.mark.parametrize("data", [
    "{", "{}", "[{}]", '[{"item_key":" "}]', '[{"item_key":"X"}]',
    '[{"item_key":"X","add_collections":"a/b"}]', '[{"item_key":"X","remove_collections":[[]]}]',
    '[{"item_key":"X","add_tags":["t"]}]',
    '[{"item_key":"X","add_collections":["A"]},{"item_key":"Y","remove_tags":["t"]}]',
])
def test_invalid_proposal(data, proposal, capsys, request_mock):
    Path(proposal).write_text(data, encoding="utf-8")
    result = run_cli(capsys, 2, "apply", proposal, "--execute")
    assert result["mode"] == "execute"
    if "_tags" in data:
        assert "collections" in result["error"] and "tags" in result["error"]
    assert rpc("apply", {"proposal_path": proposal, "execute": True}, error=True) == result
    request_mock.assert_not_called()


def test_move_gate_and_explicit_key(proposal, request_mock, capsys):
    Path(proposal).write_text('[{"item_key":"X","remove_collections":[["A"]]}]', encoding="utf-8")
    for flags in ([], ["--execute"]):
        result = run_cli(capsys, 2, "apply", proposal, *flags)
        assert "--allow-move" in result["error"]
    rpc("apply", {"proposal_path": proposal, "execute": True}, error=True)
    request_mock.assert_not_called()
    result = run_cli(capsys, 0, "apply", proposal, "--execute", "--allow-move", "--idempotency-key", "move1")
    assert result["idempotencyKey"] == "move1"
    request_mock.assert_called_once_with("POST", "/v1/organize/apply", {
        "allowMove": True, "idempotencyKey": "move1",
        "operations": [{"itemKey": "X", "addCollections": [], "removeCollections": [["A"]]}],
    })


def test_replay_and_history(proposal, request_mock, capsys):
    result = run_cli(capsys, 0, "apply", proposal, "--execute")
    assert result == run_cli(capsys, 0, "apply", proposal, "--execute")
    assert result == rpc("apply", {"proposal_path": proposal, "execute": True})
    canonical = json.dumps({"allowMove": False, "operations": result["operations"]},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    key = hashlib.sha256(canonical.encode()).hexdigest()
    assert result["idempotencyKey"] == key
    assert [c.args[2]["idempotencyKey"] for c in request_mock.call_args_list] == [key] * 3
    assert result["snapshotId"] == "s1" and result["appliedCount"] == 1
    assert result["applied"] == [{"itemKey": "X"}]
    lines = (Path.home() / ".zotbatch/organize-history.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for line in lines:
        record = json.loads(line)
        assert datetime.fromisoformat(record.pop("at")).utcoffset() == timedelta(0)
        assert record == {
            "proposal_hash": hashlib.sha256(Path(proposal).read_bytes()).hexdigest(),
            "idempotencyKey": key, "snapshotId": "s1", "appliedCount": 1,
        }


def test_history_warning_and_human_output(proposal, capsys):
    (Path.home() / ".zotbatch").touch()
    assert run_cli(capsys, 0, "apply", proposal, "--execute")["warnings"]
    assert main(["organize", "apply", proposal, "--execute"]) == 0
    out = capsys.readouterr()
    assert "snapshotId: s1" in out.out and "zotbatch organize undo s1" in out.out
    assert "organize-history" in out.err


@pytest.mark.parametrize(("status", "expected"), [
    (400, 2), (404, 2), (409, 2), (422, 2), (401, 1), (403, 1), (500, 1), (None, 1),
])
def test_apply_failure(status, expected, proposal, capsys, request_mock):
    if status:
        request_mock.return_value = (status, {"error": "failed"})
    else:
        request_mock.side_effect = ConnectionRefusedError("unreachable")
    run_cli(capsys, expected, "apply", proposal, "--execute")
    assert not (Path.home() / ".zotbatch").exists()


def test_undo_conflict_force_missing(capsys, request_mock):
    request_mock.return_value = (200, {"ok": True, "restored": ["X"], "conflicts": ["Y"]})
    result = run_cli(capsys, 2, "undo", "s1")
    assert result["restoredCount"] == 1 and result["conflicts"] == ["Y"]
    assert result == rpc("undo", {"snapshot_id": "s1"}, error=True)
    request_mock.assert_called_with("POST", "/v1/organize/undo", {"snapshotId": "s1", "force": False})
    assert run_cli(capsys, 0, "undo", "s1", "--force")["conflicts"] == ["Y"]
    request_mock.assert_called_with("POST", "/v1/organize/undo", {"snapshotId": "s1", "force": True})
    request_mock.return_value = (404, {"error": "not found"})
    error = run_cli(capsys, 2, "undo", "s1")["error"]
    assert "重启" in error and "500" in error and "失效" in error


def test_mcp_schemas_and_boolean_guards(proposal, request_mock):
    schemas = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}
    assert len(schemas) == 17 and "zotbatch_items_create" not in schemas
    for name, required, flags in (
        ("apply", "proposal_path", ["execute", "allow_move"]), ("undo", "snapshot_id", ["force"]),
    ):
        schema = schemas["zotbatch_organize_" + name]
        assert schema["required"] == [required]
        for flag in flags:
            assert schema["properties"][flag]["default"] is False
            rpc(name, {required: proposal, flag: "false"}, error=True)
    request_mock.assert_not_called()
