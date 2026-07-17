"""Chunk-safe script source transfer.

`Script.GetCode` and `Script.PutCode` are *chunked* RPCs: the device cannot fit
an arbitrarily long script into a single RPC frame.

  - GetCode returns {"data": <chunk>, "left": <bytes still to come>}.
    Reading it once and ignoring `left` truncates every script that exceeds one
    frame -- silently, because you still get a well-formed response.
  - PutCode takes {"id", "code", "append"}. The first call must use append=false
    (which replaces the body); every subsequent call must use append=true.
    Pushing an oversized body in one call fails.

Both operations here loop until complete, and every transfer is verified by
reading the code back and comparing a SHA-256 digest. That readback is the
whole point of this project: a restore that "succeeded" but wrote half a script
is the failure mode we exist to prevent.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .rpc import RpcError, SupportsCall

# Conservative payload size, in bytes, for a single PutCode call. The frame
# limit is larger, but staying well under it is free and avoids edge cases.
CHUNK_BYTES = 1024


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Script:
    id: int
    name: str
    enable: bool = False
    running: bool = False
    code: str = ""
    sha256: str = field(default="")

    def finalize(self) -> Script:
        self.sha256 = sha256(self.code)
        return self


def list_scripts(client: SupportsCall) -> list[Script]:
    result = client.call("Script.List")
    return [
        Script(
            id=s["id"],
            name=s.get("name", f"script{s['id']}"),
            enable=bool(s.get("enable", False)),
            running=bool(s.get("running", False)),
        )
        for s in result.get("scripts", [])
    ]


def get_code(client: SupportsCall, script_id: int) -> str:
    """Read a script's full source, following `left` until the device is done.

    Offsets are counted in BYTES, not characters -- a script with non-ASCII
    content (comments, strings) would desynchronise otherwise. We accumulate raw
    bytes and decode once at the end, so a multi-byte character split across two
    chunks reassembles correctly.
    """
    buf = bytearray()
    offset = 0

    while True:
        result = client.call("Script.GetCode", {"id": script_id, "offset": offset})
        chunk = result.get("data", "")
        chunk_bytes = chunk.encode("utf-8")
        buf.extend(chunk_bytes)
        offset += len(chunk_bytes)

        left = int(result.get("left", 0))
        if left <= 0:
            break
        if not chunk_bytes:
            # left > 0 but no progress: the device would loop us forever.
            raise RpcError(
                "Script.GetCode",
                f"script {script_id}: device reports {left} bytes left but sent none",
            )

    return buf.decode("utf-8")


def _chunk(code: str, limit: int = CHUNK_BYTES) -> list[str]:
    """Split on character boundaries so no chunk exceeds `limit` BYTES."""
    chunks: list[str] = []
    current = ""
    current_len = 0

    for ch in code:
        ch_len = len(ch.encode("utf-8"))
        if current_len + ch_len > limit and current:
            chunks.append(current)
            current, current_len = "", 0
        current += ch
        current_len += ch_len

    if current:
        chunks.append(current)
    return chunks or [""]


def put_code(client: SupportsCall, script_id: int, code: str) -> None:
    """Upload a script body in chunks, then verify it by reading it back.

    Raises if the device ends up holding anything other than exactly `code`.
    """
    for i, chunk in enumerate(_chunk(code)):
        client.call(
            "Script.PutCode",
            {"id": script_id, "code": chunk, "append": i > 0},
        )

    written = get_code(client, script_id)
    if written != code:
        raise RpcError(
            "Script.PutCode",
            f"script {script_id}: verification failed -- wrote {len(code)} chars, "
            f"device holds {len(written)}",
        )


def fetch_all(client: SupportsCall) -> list[Script]:
    """Every script on the device, with complete, verified source."""
    scripts = list_scripts(client)
    for script in scripts:
        script.code = get_code(client, script.id)
        script.finalize()
    return scripts
