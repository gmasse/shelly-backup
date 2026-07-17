"""The tests that justify this project existing.

The bug we are guarding against, as shipped by at least one other Shelly tool:
call Script.GetCode once, read `data`, ignore `left`. It looks like it works --
you get a well-formed response and a plausible-looking script -- but every
script longer than one RPC frame is silently cut off. The mirror bug on restore
pushes the whole body in one PutCode, which the device rejects.

test_naive_single_call_truncates() pins that failure mode explicitly, so nobody
"simplifies" get_code() back into it later.
"""

from __future__ import annotations

import pytest
from fake_device import MAX_FRAME, FakeShelly

from shelly_backup.rpc import RpcError
from shelly_backup.scripts import (
    CHUNK_BYTES,
    fetch_all,
    get_code,
    put_code,
    sha256,
)

# A script several frames long, like any real automation.
LONG_SCRIPT = "\n".join(f"// line {i}: switch handling, timers, MQTT publish" for i in range(200))
UNICODE_SCRIPT = "// température: café ☕ dépassé\n" + ("let x = 'é';\n" * 100)


def seed(device: FakeShelly, name: str, code: str, enable: bool = True) -> int:
    sid: int = device.call("Script.Create", {"name": name})["id"]
    device.scripts[sid]["code"] = code
    device.scripts[sid]["enable"] = enable
    return sid


def test_long_script_reads_completely() -> None:
    device = FakeShelly()
    sid = seed(device, "solar", LONG_SCRIPT)

    assert len(LONG_SCRIPT.encode()) > MAX_FRAME, "test script must span frames"
    assert get_code(device, sid) == LONG_SCRIPT


def test_naive_single_call_truncates() -> None:
    """Pin the upstream bug: one GetCode call does NOT return the whole script."""
    device = FakeShelly()
    sid = seed(device, "solar", LONG_SCRIPT)

    naive = device.call("Script.GetCode", {"id": sid})["data"]

    assert naive != LONG_SCRIPT
    assert LONG_SCRIPT.startswith(naive)  # a plausible-looking prefix: the trap
    assert device.call("Script.GetCode", {"id": sid})["left"] > 0


def test_naive_single_put_is_rejected() -> None:
    """Pin the mirror bug: one PutCode call cannot carry a long body."""
    device = FakeShelly()
    sid = seed(device, "solar", "")

    with pytest.raises(RpcError):
        device.call("Script.PutCode", {"id": sid, "code": LONG_SCRIPT, "append": False})


def test_put_code_round_trips() -> None:
    device = FakeShelly()
    sid = seed(device, "solar", "")

    put_code(device, sid, LONG_SCRIPT)  # verifies by readback internally

    assert device.scripts[sid]["code"] == LONG_SCRIPT
    assert get_code(device, sid) == LONG_SCRIPT


def test_put_code_replaces_rather_than_appends() -> None:
    """First chunk must use append=false, or restores concatenate onto old code."""
    device = FakeShelly()
    sid = seed(device, "solar", "OLD CODE THAT MUST BE GONE\n" * 20)

    put_code(device, sid, LONG_SCRIPT)

    assert device.scripts[sid]["code"] == LONG_SCRIPT
    assert "OLD CODE" not in device.scripts[sid]["code"]


def test_unicode_survives_chunk_boundaries() -> None:
    device = FakeShelly()
    sid = seed(device, "accents", "")

    put_code(device, sid, UNICODE_SCRIPT)

    assert get_code(device, sid) == UNICODE_SCRIPT
    assert sha256(get_code(device, sid)) == sha256(UNICODE_SCRIPT)


def test_empty_script() -> None:
    device = FakeShelly()
    sid = seed(device, "blank", "")
    assert get_code(device, sid) == ""


def test_fetch_all_returns_verified_code() -> None:
    device = FakeShelly()
    seed(device, "solar", LONG_SCRIPT, enable=True)
    seed(device, "boiler", UNICODE_SCRIPT, enable=False)

    scripts = fetch_all(device)

    assert [s.name for s in scripts] == ["solar", "boiler"]
    assert scripts[0].code == LONG_SCRIPT
    assert scripts[0].sha256 == sha256(LONG_SCRIPT)
    assert scripts[0].enable is True
    assert scripts[1].enable is False


def test_get_code_raises_when_device_stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    """left > 0 but no data must raise, not spin forever."""
    device = FakeShelly()
    sid = seed(device, "stuck", "x")
    monkeypatch.setattr(device, "_Script_GetCode", lambda p: {"data": "", "left": 99})

    with pytest.raises(RpcError, match=r"left|sent none"):
        get_code(device, sid)


def test_chunk_size_is_conservative() -> None:
    assert CHUNK_BYTES <= 1024
