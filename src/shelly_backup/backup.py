"""Pull a device's full local state to a git-friendly directory tree.

Layout, one directory per device:

    <outdir>/<device>/
        manifest.json        device info, checksums, tool version, timestamp
        config.json          Shelly.GetConfig (all components)
        kvs.json             key-value store (if the device has one)
        scripts/
            01_solar.js      real .js files -- diffable, greppable, editable
            01_solar.json     {id, name, enable, running, sha256, bytes}

Scripts are stored as actual source files rather than JSON-escaped blobs so a
plain `git diff` shows what changed in your automation. The manifest's checksums
are what `verify` and `restore` check against.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .rpc import SupportsCall, supports
from .scripts import Script, fetch_all, sha256

# Secrets are never returned by the API (Wi-Fi/auth passwords come back
# redacted), so they cannot be captured here -- or restored. Record them
# elsewhere. See README.
SECRET_NOTE = "passwords are redacted by the device API and are not in this backup"


def safe_name(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return slug or "unnamed"


def backup_device(client: SupportsCall, name: str, outdir: Path) -> dict[str, Any]:
    """Back up one device. Raises RpcError on any incomplete read."""
    device_dir = outdir / safe_name(name)
    scripts_dir = device_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    info = client.call("Shelly.GetDeviceInfo")
    config = client.call("Shelly.GetConfig")

    # Scripts: fetch_all raises rather than returning partial code.
    scripts: list[Script] = fetch_all(client)

    # Absence of KVS is not an error; failure to ask about it is.
    kvs: dict[str, Any] = {}
    if supports(client, "KVS.GetMany"):
        kvs = client.call("KVS.GetMany").get("items", {})

    for script in scripts:
        stem = f"{script.id:02d}_{safe_name(script.name)}"
        (scripts_dir / f"{stem}.js").write_text(script.code, encoding="utf-8")
        (scripts_dir / f"{stem}.json").write_text(
            json.dumps(
                {
                    "id": script.id,
                    "name": script.name,
                    "enable": script.enable,
                    "running": script.running,
                    "sha256": script.sha256,
                    "bytes": len(script.code.encode("utf-8")),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    (device_dir / "config.json").write_text(
        json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if kvs:
        (device_dir / "kvs.json").write_text(
            json.dumps(kvs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    manifest = {
        "tool": "shelly-backup",
        "tool_version": __version__,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "device": {
            "name": name,
            "id": info.get("id"),
            "model": info.get("model"),
            "app": info.get("app"),
            "gen": info.get("gen"),
            "firmware": info.get("ver"),
            "mac": info.get("mac"),
        },
        "scripts": [
            {
                "id": s.id,
                "name": s.name,
                "enable": s.enable,
                "sha256": s.sha256,
                "bytes": len(s.code.encode("utf-8")),
            }
            for s in scripts
        ],
        "config_sha256": sha256(json.dumps(config, sort_keys=True)),
        "has_kvs": bool(kvs),
        "note": SECRET_NOTE,
    }
    (device_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def load_manifest(device_dir: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(
        (device_dir / "manifest.json").read_text(encoding="utf-8")
    )
    return manifest


def load_scripts(device_dir: Path) -> list[Script]:
    """Rehydrate scripts from disk, checking each against its recorded digest."""
    manifest = load_manifest(device_dir)
    scripts_dir = device_dir / "scripts"
    out: list[Script] = []

    for entry in manifest.get("scripts", []):
        stem = f"{entry['id']:02d}_{safe_name(entry['name'])}"
        path = scripts_dir / f"{stem}.js"
        if not path.exists():
            raise FileNotFoundError(f"missing script source: {path}")
        code = path.read_text(encoding="utf-8")

        actual = sha256(code)
        if actual != entry["sha256"]:
            raise ValueError(
                f"{path.name}: checksum mismatch (backup corrupt or hand-edited).\n"
                f"  expected {entry['sha256']}\n  actual   {actual}\n"
                f"If you edited this on purpose, set this script's sha256 to {actual} "
                f"in manifest.json. If you did not, re-run 'shelly-backup backup'."
            )

        out.append(
            Script(
                id=entry["id"],
                name=entry["name"],
                enable=entry.get("enable", False),
                code=code,
                sha256=actual,
            )
        )
    return out


def verify(device_dir: Path) -> list[str]:
    """Check a backup on disk. Returns a list of problems (empty == healthy)."""
    problems: list[str] = []
    try:
        load_scripts(device_dir)
    except (ValueError, FileNotFoundError) as exc:
        problems.append(str(exc))

    config_path = device_dir / "config.json"
    if not config_path.exists():
        problems.append("config.json is missing")
    else:
        manifest = load_manifest(device_dir)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if sha256(json.dumps(config, sort_keys=True)) != manifest.get("config_sha256"):
            problems.append("config.json does not match its recorded checksum")
    return problems
