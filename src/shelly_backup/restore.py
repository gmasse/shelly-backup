"""Push a backup back onto a device.

Three deliberate safety decisions:

1. **Dry-run is the default.** You must pass --yes to touch a device.

2. **Network components are skipped by default.** Restoring `wifi`, `eth`,
   `cloud`, `mqtt` or `ws` onto a live device is the fastest way to lock
   yourself out of it -- and since the API redacts passwords, a restored `wifi`
   block would carry an *empty* password anyway. Opt in with --include-network
   only when you know what you're doing (e.g. a bench device on its AP).

3. **Scripts are matched by name and updated in place.** Blindly calling
   Script.Create for every script duplicates the whole set on a device that
   already has them. We reuse the existing slot, stop the script, replace its
   body, then restore its enable flag.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backup import load_manifest, load_scripts
from .rpc import RpcError, SupportsCall
from .scripts import Script, list_scripts, put_code

# Connectivity components: restoring these can strand a device. Skipped unless
# --include-network is given.
NETWORK_COMPONENTS = {"wifi", "eth", "cloud", "mqtt", "ws", "ble"}

# Read-only / device-identity keys that SetConfig will reject or that should
# never move between devices.
READONLY_KEYS = {"mac", "fw_id", "id", "model", "gen", "available_updates"}


@dataclass
class Action:
    target: str
    detail: str
    applied: bool = False
    error: str | None = None

    def __str__(self) -> str:
        if self.error:
            return f"  FAIL  {self.target}: {self.error}"
        mark = "OK" if self.applied else "would"
        return f"  {mark:<5} {self.target}: {self.detail}"


def _strip_readonly(cfg: Any) -> Any:
    if isinstance(cfg, dict):
        return {k: _strip_readonly(v) for k, v in cfg.items() if k not in READONLY_KEYS}
    return cfg


def restore_scripts(
    client: SupportsCall,
    scripts: list[Script],
    apply: bool,
    prune: bool = False,
) -> list[Action]:
    """Restore script bodies. Existing scripts are updated, never duplicated."""
    actions: list[Action] = []
    existing = {s.name: s for s in list_scripts(client)}

    for script in scripts:
        current = existing.get(script.name)
        verb = "update existing" if current else "create"
        size = len(script.code.encode("utf-8"))
        action = Action(
            target=f"script '{script.name}'",
            detail=f"{verb}, {size} bytes, enable={script.enable}",
        )

        if not apply:
            actions.append(action)
            continue

        try:
            if current:
                script_id = current.id
                if current.running:
                    client.call("Script.Stop", {"id": script_id})
            else:
                script_id = client.call("Script.Create", {"name": script.name})["id"]

            # Chunked upload + readback verification (raises on mismatch).
            put_code(client, script_id, script.code)
            client.call(
                "Script.SetConfig",
                {"id": script_id, "config": {"enable": script.enable}},
            )
            action.applied = True
        except RpcError as exc:
            action.error = str(exc)

        actions.append(action)

    if prune:
        wanted = {s.name for s in scripts}
        for name, script in existing.items():
            if name in wanted:
                continue
            action = Action(target=f"script '{name}'", detail="delete (not in backup)")
            if apply:
                try:
                    client.call("Script.Delete", {"id": script.id})
                    action.applied = True
                except RpcError as exc:
                    action.error = str(exc)
            actions.append(action)

    return actions


def restore_config(
    client: SupportsCall,
    config: dict[str, Any],
    apply: bool,
    include_network: bool = False,
) -> list[Action]:
    """Reapply per-component config via <Component>.SetConfig.

    There is no single 'import config' RPC in stock firmware, so this walks the
    components. Each is independent: one failure does not abort the rest, but it
    IS reported and drives a non-zero exit code.
    """
    actions: list[Action] = []

    for key, cfg in sorted(config.items()):
        component = key.split(":")[0]

        if component == "script":
            continue  # handled by restore_scripts
        if component in NETWORK_COMPONENTS and not include_network:
            actions.append(
                Action(target=key, detail="SKIPPED (network component; --include-network to force)")
            )
            continue
        if not isinstance(cfg, dict):
            continue

        payload = _strip_readonly(cfg)
        method = f"{component.capitalize()}.SetConfig"
        action = Action(target=key, detail=f"{method}")

        if not apply:
            actions.append(action)
            continue

        params: dict[str, Any] = {"config": payload}
        if ":" in key:
            params["id"] = int(key.split(":")[1])

        try:
            client.call(method, params)
            action.applied = True
        except RpcError as exc:
            action.error = str(exc)
        actions.append(action)

    return actions


def restore_kvs(client: SupportsCall, kvs: dict[str, Any], apply: bool) -> list[Action]:
    actions: list[Action] = []
    for key, item in sorted(kvs.items()):
        value = item.get("value") if isinstance(item, dict) else item
        action = Action(target=f"kvs '{key}'", detail="set")
        if apply:
            try:
                client.call("KVS.Set", {"key": key, "value": value})
                action.applied = True
            except RpcError as exc:
                action.error = str(exc)
        actions.append(action)
    return actions


def restore_device(
    client: SupportsCall,
    device_dir: Path,
    apply: bool = False,
    include_network: bool = False,
    prune_scripts: bool = False,
    skip_config: bool = False,
) -> list[Action]:
    """Restore one device from a backup directory.

    Scripts are verified on disk (checksums) before anything is sent, and again
    on the device after upload.
    """
    manifest = load_manifest(device_dir)
    scripts = load_scripts(device_dir)  # raises on checksum mismatch

    # Warn loudly if restoring onto different hardware than was backed up.
    info = client.call("Shelly.GetDeviceInfo")
    saved_model = manifest["device"].get("model")
    if saved_model and info.get("model") != saved_model:
        raise RpcError(
            "Shelly.GetDeviceInfo",
            f"model mismatch: backup is from {saved_model}, target is "
            f"{info.get('model')}. Refusing: component layouts differ between models, "
            f"so this config could misconfigure or lock out the target.",
        )

    actions: list[Action] = []

    if not skip_config:
        config = json.loads((device_dir / "config.json").read_text(encoding="utf-8"))
        actions += restore_config(client, config, apply, include_network)

    actions += restore_scripts(client, scripts, apply, prune_scripts)

    kvs_path = device_dir / "kvs.json"
    if kvs_path.exists():
        kvs = json.loads(kvs_path.read_text(encoding="utf-8"))
        actions += restore_kvs(client, kvs, apply)

    return actions
