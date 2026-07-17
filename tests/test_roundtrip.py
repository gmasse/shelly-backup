"""Full backup -> disk -> restore round trips against the fake device."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fake_device import FakeShelly

from shelly_backup.backup import backup_device, load_scripts, verify
from shelly_backup.restore import restore_device, restore_scripts
from shelly_backup.rpc import RpcError
from shelly_backup.scripts import fetch_all, get_code, list_scripts

LONG = "\n".join(f"// automation line {i}" for i in range(150))
OTHER = "\n".join(f"// boiler line {i}" for i in range(120))


def seed(device: FakeShelly, name: str, code: str, enable: bool = True) -> int:
    sid: int = device.call("Script.Create", {"name": name})["id"]
    device.scripts[sid].update(code=code, enable=enable)
    return sid


@pytest.fixture
def device() -> FakeShelly:
    d = FakeShelly()
    seed(d, "solar", LONG, enable=True)
    seed(d, "boiler", OTHER, enable=False)
    d.kvs["last_run"] = "2026-01-01"
    return d


def test_backup_writes_full_script_sources(device: FakeShelly, tmp_path: Path) -> None:
    manifest = backup_device(device, "kitchen", tmp_path)

    solar = tmp_path / "kitchen" / "scripts" / "01_solar.js"
    assert solar.read_text() == LONG  # complete, not truncated
    assert manifest["scripts"][0]["bytes"] == len(LONG.encode())
    assert not verify(tmp_path / "kitchen")  # no problems


def test_backup_is_git_friendly(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    files = {p.name for p in (tmp_path / "kitchen").rglob("*") if p.is_file()}
    assert {"manifest.json", "config.json", "kvs.json"} <= files
    assert "01_solar.js" in files  # real .js, diffable


def test_missing_kvs_component_is_not_an_error(tmp_path: Path) -> None:
    """A device with no KVS component backs up fine, without a kvs.json."""
    bare = FakeShelly()
    seed(bare, "solar", LONG)
    monkey = pytest.MonkeyPatch()
    monkey.delattr(FakeShelly, "_KVS_GetMany")

    manifest = backup_device(bare, "kitchen", tmp_path)

    monkey.undo()
    assert manifest["has_kvs"] is False
    assert not (tmp_path / "kitchen" / "kvs.json").exists()


def test_kvs_transport_failure_is_not_silently_empty(
    device: FakeShelly, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that HAS KVS but fails mid-read must raise, not write {}.

    Pins the swallow: `except RpcError: pass` around KVS.GetMany turned a
    dropped connection into a backup that looks complete and isn't.
    """

    def unreachable(p: dict[str, Any]) -> dict[str, Any]:
        raise RpcError("KVS.GetMany", "connection reset")

    monkeypatch.setattr(device, "_KVS_GetMany", unreachable)

    with pytest.raises(RpcError, match=r"KVS\.GetMany"):
        backup_device(device, "kitchen", tmp_path)


def test_verify_detects_corruption(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    js = tmp_path / "kitchen" / "scripts" / "01_solar.js"
    js.write_text(LONG + "\n// tampered")

    problems = verify(tmp_path / "kitchen")
    assert problems and "checksum mismatch" in problems[0]

    with pytest.raises(ValueError, match="checksum mismatch"):
        load_scripts(tmp_path / "kitchen")


def test_restore_to_wiped_device(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)

    target = FakeShelly()  # factory-fresh: no scripts
    actions = restore_device(target, tmp_path / "kitchen", apply=True)

    assert not [a for a in actions if a.error]
    restored = {s.name: s for s in fetch_all(target)}
    assert restored["solar"].code == LONG
    assert restored["boiler"].code == OTHER
    assert restored["solar"].enable is True
    assert restored["boiler"].enable is False
    assert target.kvs["last_run"] == "2026-01-01"


def test_restore_does_not_duplicate_existing_scripts(device: FakeShelly, tmp_path: Path) -> None:
    """Restoring onto a device that already has the scripts must update in place."""
    backup_device(device, "kitchen", tmp_path)

    restore_device(device, tmp_path / "kitchen", apply=True)

    names = [s.name for s in list_scripts(device)]
    assert names == ["solar", "boiler"]  # not doubled
    assert len(names) == len(set(names))


def test_restore_replaces_drifted_code(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)

    # Someone edits the live device badly...
    device.scripts[1]["code"] = "// broken edit"
    restore_device(device, tmp_path / "kitchen", apply=True)

    assert get_code(device, 1) == LONG  # ...and we put it back, exactly


def test_dry_run_touches_nothing(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    target = FakeShelly()

    actions = restore_device(target, tmp_path / "kitchen", apply=False)

    assert actions and all(not a.applied for a in actions)
    assert target.scripts == {}
    assert "Script.Create" not in target.calls


def test_network_components_skipped_by_default(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    target = FakeShelly()

    actions = restore_device(target, tmp_path / "kitchen", apply=True)

    wifi = next(a for a in actions if a.target == "wifi")
    assert "SKIPPED" in wifi.detail
    assert "Wifi.SetConfig" not in target.calls


def test_network_restored_only_when_requested(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    target = FakeShelly()

    restore_device(target, tmp_path / "kitchen", apply=True, include_network=True)

    assert "Wifi.SetConfig" in target.calls


def test_model_mismatch_is_refused(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    wrong = FakeShelly(model="SNSW-001X16EU")  # a Mini 1PM, not a Pro

    with pytest.raises(Exception, match="model mismatch"):
        restore_device(wrong, tmp_path / "kitchen", apply=True)


def test_prune_removes_scripts_not_in_backup(device: FakeShelly, tmp_path: Path) -> None:
    backup_device(device, "kitchen", tmp_path)
    seed(device, "rogue", "// added later")

    restore_device(device, tmp_path / "kitchen", apply=True, prune_scripts=True)

    assert "rogue" not in [s.name for s in list_scripts(device)]


def test_restore_reports_failures_instead_of_hiding_them(
    device: FakeShelly, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_device(device, "kitchen", tmp_path)
    target = FakeShelly()

    def boom(p: dict[str, Any]) -> dict[str, Any]:
        raise RpcError("Script.Create", "device is angry")

    monkeypatch.setattr(target, "_Script_Create", boom)
    actions = restore_scripts(target, load_scripts(tmp_path / "kitchen"), apply=True)

    assert [a for a in actions if a.error]  # surfaced, not swallowed
