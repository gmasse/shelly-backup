"""The transport's auth edge, which the CLI's password retry keys off.

Every other test in the suite talks to a SupportsCall implementation, so nothing
else proves a real 401 becomes RpcAuthError rather than a plain RpcError.
"""

from __future__ import annotations

from typing import Any

import pytest
import requests

from shelly_backup.rpc import RpcAuthError, RpcClient, RpcError


def response(status: int) -> requests.Response:
    """A real Response: a hand-rolled stub fails RpcClient's session annotation."""
    resp = requests.Response()
    resp.status_code = status
    return resp


def client_returning(status: int, monkeypatch: pytest.MonkeyPatch) -> RpcClient:
    session = requests.Session()
    monkeypatch.setattr(session, "post", lambda *a, **k: response(status))
    return RpcClient(host="192.0.2.1", session=session)


def test_401_raises_rpc_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_returning(401, monkeypatch)

    with pytest.raises(RpcAuthError):
        client.call("Shelly.GetDeviceInfo")


def test_rpc_auth_error_is_an_rpc_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing `except RpcError` handlers must keep catching a 401."""
    client = client_returning(401, monkeypatch)

    with pytest.raises(RpcError):
        client.call("Shelly.GetDeviceInfo")


def test_other_http_errors_are_not_auth_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 500 must not send the CLI off asking for a password."""
    client = client_returning(500, monkeypatch)

    with pytest.raises(RpcError) as exc:
        client.call("Shelly.GetDeviceInfo")
    assert not isinstance(exc.value, RpcAuthError)


def test_transport_failure_is_not_an_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    session = requests.Session()

    def unreachable(*args: Any, **kwargs: Any) -> requests.Response:
        raise requests.ConnectionError("no route to host")

    monkeypatch.setattr(session, "post", unreachable)
    client = RpcClient(host="192.0.2.1", session=session)

    with pytest.raises(RpcError) as exc:
        client.call("Shelly.GetDeviceInfo")
    assert not isinstance(exc.value, RpcAuthError)
