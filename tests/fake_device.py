"""An in-memory Shelly that chunks exactly like real firmware.

This is the whole test rig. It refuses to hand back more than MAX_FRAME bytes of
script source per GetCode call, and rejects any PutCode larger than MAX_FRAME --
which is precisely the behaviour that naive implementations get wrong.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from shelly_backup.rpc import RpcError

# Real firmware accepts roughly a kilobyte of script payload per RPC frame.
# The test scripts are several KB, so every transfer still spans many chunks.
MAX_FRAME = 1024


class FakeShelly:
    """Implements the subset of the RPC surface that shelly-backup uses."""

    def __init__(self, model: str = "SPSW-201PE16EU") -> None:
        self.model = model
        self.scripts: dict[int, dict[str, Any]] = {}
        self.config: dict[str, Any] = {
            "switch:0": {"id": 0, "name": "relay", "initial_state": "off"},
            "wifi": {"sta": {"ssid": "home", "pass": None}},
            "sys": {"device": {"name": "test", "mac": "AABBCCDDEEFF"}},
        }
        self.kvs: dict[str, Any] = {}
        self.calls: list[str] = []
        self._next_id = 1

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(method)
        params = params or {}
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = getattr(
            self, f"_{method.replace('.', '_')}", None
        )
        if handler is None:
            raise RpcError(method, {"code": 404, "message": "No handler"})
        return handler(params)

    # --- device -----------------------------------------------------------
    def _Shelly_ListMethods(self, p: dict[str, Any]) -> dict[str, Any]:
        """Advertise exactly the handlers this fake implements.

        Derived from the same naming convention `call` dispatches on, so the
        advertised surface cannot drift from the implemented one.
        """
        return {
            "methods": sorted(
                attr[1:].replace("_", ".", 1)
                for attr in dir(self)
                if not attr.startswith("__")
                and attr.startswith("_")
                and attr[1:2].isupper()
                and callable(getattr(self, attr))
            )
        }

    def _Shelly_GetDeviceInfo(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"id": "shellypro1pm-aabb", "model": self.model, "gen": 2, "ver": "1.4.4"}

    def _Shelly_GetConfig(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.config

    # --- scripts ----------------------------------------------------------
    def _Script_List(self, p: dict[str, Any]) -> dict[str, Any]:
        return {
            "scripts": [
                {"id": i, "name": s["name"], "enable": s["enable"], "running": s["running"]}
                for i, s in sorted(self.scripts.items())
            ]
        }

    def _Script_Create(self, p: dict[str, Any]) -> dict[str, Any]:
        sid = self._next_id
        self._next_id += 1
        self.scripts[sid] = {"name": p["name"], "code": "", "enable": False, "running": False}
        return {"id": sid}

    def _Script_Delete(self, p: dict[str, Any]) -> dict[str, Any]:
        self.scripts.pop(p["id"], None)
        return {}

    def _Script_Stop(self, p: dict[str, Any]) -> dict[str, Any]:
        self.scripts[p["id"]]["running"] = False
        return {}

    def _Script_SetConfig(self, p: dict[str, Any]) -> dict[str, Any]:
        self.scripts[p["id"]]["enable"] = bool(p["config"].get("enable", False))
        return {}

    def _Script_GetCode(self, p: dict[str, Any]) -> dict[str, Any]:
        """Return at most MAX_FRAME bytes, reporting how many remain."""
        script = self.scripts.get(p["id"])
        if script is None:
            raise RpcError("Script.GetCode", {"code": 404, "message": "No such script"})

        blob = script["code"].encode("utf-8")
        offset = int(p.get("offset", 0))
        window = blob[offset : offset + MAX_FRAME]
        left = max(0, len(blob) - (offset + len(window)))

        # Never split a multi-byte character across frames (real firmware
        # transfers text, not raw bytes).
        while window:
            try:
                text = window.decode("utf-8")
                break
            except UnicodeDecodeError:
                window = window[:-1]
                left += 1
        else:
            text = ""

        return {"data": text, "left": left}

    def _Script_PutCode(self, p: dict[str, Any]) -> dict[str, Any]:
        script = self.scripts.get(p["id"])
        if script is None:
            raise RpcError("Script.PutCode", {"code": 404, "message": "No such script"})

        code = p["code"]
        if len(code.encode("utf-8")) > MAX_FRAME:
            raise RpcError(
                "Script.PutCode",
                {"code": 400, "message": "Payload too large for one frame"},
            )

        if p.get("append"):
            script["code"] += code
        else:
            script["code"] = code
        return {"len": len(script["code"])}

    # --- kvs --------------------------------------------------------------
    def _KVS_GetMany(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"items": {k: {"value": v} for k, v in self.kvs.items()}}

    def _KVS_Set(self, p: dict[str, Any]) -> dict[str, Any]:
        self.kvs[p["key"]] = p["value"]
        return {}

    # --- config -----------------------------------------------------------
    def _Switch_SetConfig(self, p: dict[str, Any]) -> dict[str, Any]:
        self.config[f"switch:{p['id']}"] = p["config"]
        return {"restart_required": False}

    def _Sys_SetConfig(self, p: dict[str, Any]) -> dict[str, Any]:
        self.config["sys"] = p["config"]
        return {"restart_required": False}

    def _Wifi_SetConfig(self, p: dict[str, Any]) -> dict[str, Any]:
        self.config["wifi"] = p["config"]
        return {"restart_required": True}
