"""Minimal JSON-RPC client for Shelly Gen2+ devices over local HTTP.

Design rule for this whole project: **never swallow an error.** A backup that
silently omits data is worse than no backup, because you trust it.
"""

from __future__ import annotations

from typing import Any, Protocol

import requests
from requests.auth import HTTPDigestAuth


class RpcError(RuntimeError):
    """A device returned a JSON-RPC error, or the transport failed."""

    def __init__(self, method: str, detail: Any) -> None:
        self.method = method
        self.detail = detail
        super().__init__(f"RPC {method} failed: {detail}")


class RpcAuthError(RpcError):
    """The device rejected our credentials (HTTP 401).

    A subclass rather than a status field on RpcError: the CLI's password retry
    keys off the type, and every existing `except RpcError` still catches it.
    """


class SupportsCall(Protocol):
    """Anything that can answer a Shelly JSON-RPC call.

    Everything above the transport layer depends on this, not on `RpcClient`,
    so the in-memory test device (`tests/fake_device.py`) is a first-class
    substitute rather than an untyped stand-in.
    """

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...


class RpcClient:
    """Talks to one device at http://<host>/rpc.

    Gen2+ devices use HTTP digest auth with the fixed username 'admin'.
    """

    def __init__(
        self,
        host: str,
        password: str = "",
        username: str = "admin",
        timeout: float = 10.0,
        session: requests.Session | None = None,
    ) -> None:
        self.host = host
        self.timeout = timeout
        self._session = session or requests.Session()
        self._auth = HTTPDigestAuth(username, password) if password else None

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"id": 1, "method": method}
        if params is not None:
            body["params"] = params

        try:
            resp = self._session.post(
                f"http://{self.host}/rpc",
                json=body,
                auth=self._auth,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:  # network-level failure
            raise RpcError(method, exc) from exc

        if resp.status_code == 401:
            raise RpcAuthError(method, "authentication required or wrong password")
        try:
            resp.raise_for_status()
        except requests.HTTPError as exc:
            raise RpcError(method, exc) from exc

        try:
            data = resp.json()
        except ValueError as exc:
            raise RpcError(method, f"non-JSON response: {resp.text[:120]!r}") from exc

        if "error" in data:
            raise RpcError(method, data["error"])
        result: dict[str, Any] = data.get("result", {})
        return result


def supports(client: SupportsCall, method: str) -> bool:
    """True if the device exposes `method` (per Shelly.ListMethods).

    Transport, auth, and protocol failures propagate. A device we cannot reach
    is not the same as a device that lacks a component, and treating them alike
    is how a backup ends up silently missing data.
    """
    methods = client.call("Shelly.ListMethods").get("methods", [])
    return method in methods
