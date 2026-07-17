"""Inventory loading must fail with a message, never a traceback.

`shelly-backup backup` with no devices.yaml is the first command a new user runs.
Every failure below used to surface as a raw Python exception.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shelly_backup.cli import load_inventory


def test_missing_inventory_names_the_fix(tmp_path: Path) -> None:
    """Pin the traceback: read_text used to raise FileNotFoundError at the user."""
    with pytest.raises(SystemExit) as exc:
        load_inventory(tmp_path / "devices.yaml")

    message = str(exc.value)
    assert "no inventory found" in message
    assert "devices.example.yaml" in message  # tells them where to look
    assert "host:" in message  # and what it should contain


def test_invalid_yaml_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "devices.yaml"
    path.write_text("devices: [unclosed\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="not valid YAML"):
        load_inventory(path)


def test_non_mapping_is_reported(tmp_path: Path) -> None:
    """A bare scalar is valid YAML; .get() on it used to raise AttributeError."""
    path = tmp_path / "devices.yaml"
    path.write_text("just a string\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="expected a mapping"):
        load_inventory(path)


def test_empty_inventory_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "devices.yaml"
    path.write_text("devices: []\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="no devices defined"):
        load_inventory(path)


def test_device_missing_host_is_reported(tmp_path: Path) -> None:
    """A typo like `hostname:` used to surface as KeyError deep in cmd_backup."""
    path = tmp_path / "devices.yaml"
    path.write_text("devices:\n  - name: kitchen\n    hostname: 192.168.1.50\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="device #1 is missing host"):
        load_inventory(path)


def test_device_missing_name_and_host_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "devices.yaml"
    path.write_text("devices:\n  - password: x\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="missing name and host"):
        load_inventory(path)


def test_valid_inventory_loads(tmp_path: Path) -> None:
    path = tmp_path / "devices.yaml"
    path.write_text(
        "devices:\n"
        "  - name: kitchen\n"
        "    host: 192.168.1.50\n"
        "  - name: garage\n"
        "    host: 192.168.1.51\n"
        "    password: s3cret\n",
        encoding="utf-8",
    )

    devices = load_inventory(path)

    assert [d["name"] for d in devices] == ["kitchen", "garage"]
    assert devices[1]["password"] == "s3cret"
