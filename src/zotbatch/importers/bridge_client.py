"""Shared HTTP client for the ZotBatch Bridge plugin."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any


def _bridge_config(token_file: Path | None) -> dict[str, Any]:
    path = token_file or (Path.home() / ".zotbatch" / "bridge-token.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def discover_bridge_port(token_file: Path | None = None) -> int:
    """Use only an integer TCP port written by the plugin."""
    port = _bridge_config(token_file).get("port")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        return port
    return 23120


def discover_bridge_token(explicit_token: str | None = None, token_file: Path | None = None) -> str:
    """Resolve the Bridge Bearer token from argument, env var, or ~/.zotbatch/bridge-token.json."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("ZOTBATCH_BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return str(_bridge_config(token_file).get("token") or "").strip()


class BridgeBusinessError(Exception):
    """The Bridge rejected the requested operation."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.body = body
        super().__init__(f"Bridge HTTP {status}: {body.get('error', body)}")


class BridgeTransportError(Exception):
    """Connection, authorization, server or response failure."""


class BridgeClient:
    """Discover the active Bridge and send authenticated requests."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        token_file: Path | None = None,
        timeout: float = 30.0,
    ) -> None:
        raw_url = (
            base_url
            or os.environ.get("ZOTBATCH_BRIDGE_URL", "").strip()
            or f"http://127.0.0.1:{discover_bridge_port(token_file)}"
        )
        self.base_url = raw_url.rstrip("/")
        self.token = discover_bridge_token(token, token_file=token_file)
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                return int(resp.status), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body)
            except Exception:  # noqa: BLE001
                parsed = {"error": err_body}
            return int(exc.code), parsed if isinstance(parsed, dict) else {"error": err_body}

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            status, body = self._request("POST", path, payload)
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise BridgeTransportError(f"Bridge request failed: {exc}") from exc
        if status in {400, 404, 409, 422}:
            raise BridgeBusinessError(status, body)
        if status not in {200, 201}:
            raise BridgeTransportError(f"Bridge HTTP {status}: {body.get('error', body)}")
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise BridgeTransportError(f"Invalid Bridge response for {path}")
        return body

    def create_item(
        self,
        item: dict[str, Any],
        *,
        collection_path: list[list[str]] | None = None,
        needs_pdf: bool = False,
        batch_tag: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create metadata in at most one collection path (Bridge 0.4)."""
        payload: dict[str, Any] = {"item": item}
        if collection_path:
            if len(collection_path) != 1 or not isinstance(collection_path[0], list):
                raise ValueError("Bridge items/create accepts a single collection path")
            payload["collectionPath"] = collection_path[0]
        if needs_pdf:
            payload["needsPdf"] = True
        if batch_tag:
            payload["batchTag"] = batch_tag
        if idempotency_key:
            payload["idempotencyKey"] = idempotency_key
        return self._post("/v1/items/create", payload)

    def organize_apply(
        self,
        operations: list[dict[str, Any]],
        *,
        allow_move: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"allowMove": allow_move, "operations": operations}
        if idempotency_key:
            payload["idempotencyKey"] = idempotency_key
        return self._post("/v1/organize/apply", payload)

    def organize_undo(self, snapshot_id: str, *, force: bool = False) -> dict[str, Any]:
        return self._post("/v1/organize/undo", {"snapshotId": snapshot_id, "force": force})
