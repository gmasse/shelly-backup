# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## The invariant this project exists to protect

`Script.GetCode` and `Script.PutCode` are **chunked** RPCs. Getting this wrong
produces a well-formed response holding a *plausible prefix* of a script — the
failure looks like success. Treat the following as load-bearing:

- `get_code()` must loop until `left <= 0`. A single call silently truncates.
- `get_code()` accumulates **raw bytes** and decodes once at the end. Offsets are
  byte counts, not character counts — decoding per-chunk corrupts any multi-byte
  character split across a boundary.
- `put_code()` must send the first chunk with `append=false` and every later
  chunk with `append=true`, then **read the code back and compare SHA-256**.
- Never swallow an `RpcError`. Every failure must surface and set a non-zero exit
  code. A backup that silently omits data is worse than no backup.

`tests/test_scripts.py::test_naive_single_call_truncates` and
`test_naive_single_put_is_rejected` pin these bugs deliberately. If a refactor
makes them fail, the refactor is wrong — do not "simplify" the loops away.

## Layout

Source is a package under `src/shelly_backup/`; tests live in `tests/`. Source
modules import relatively (`from .rpc import ...`); tests import absolutely
(`from shelly_backup.scripts import ...`) and import `fake_device` bare, which
resolves only because `pythonpath = ["src", "tests"]`.

`__init__.py` defines `__version__`, imported by `cli.py` and `backup.py` and
recorded in every manifest. Keep it in sync with `pyproject.toml`.

Dependency direction: `rpc` → `scripts` → `backup`/`restore` → `cli`.

Everything above the transport takes `SupportsCall` (a Protocol in `rpc.py`),
not `RpcClient` — that is what lets `FakeShelly` be passed as a real client and
still type-check. Annotate new device-facing functions with `SupportsCall`;
reach for the concrete `RpcClient` only where a connection is constructed.

## Supported Python: 3.11 – 3.14

`requires-python = ">=3.11"`; CI tests 3.11, 3.12, 3.13, and 3.14. Where a single
version is needed (the CI lint job), use 3.14.

3.11 is the floor that constrains syntax — write for it, not for 3.14. Anything
newer (`itertools.batched` in 3.12, `Doc` in 3.13, free-threading APIs) breaks the
oldest matrix leg. Ruff's `target-version = "py311"` and `mypy`'s
`python_version = "3.11"` both enforce this, so a violation fails the lint gate
rather than only the 3.11 test job.

## Tests

uv is the package manager; `uv.lock` is committed and CI syncs with `--locked`, so
a dependency change in `pyproject.toml` must be followed by `uv sync` or CI fails.

```bash
uv sync --extra dev
uv run pytest -v
uv run pytest tests/test_scripts.py::test_naive_single_call_truncates -v   # single test
uv run ruff check . && uv run ruff format --check . && uv run mypy        # the lint gate
```

pip (`pip install -e ".[dev]"`) still works and is the documented fallback — keep it
that way: dev deps live in `[project.optional-dependencies]`, not PEP 735
`[dependency-groups]`, which pip only understands from 25.1.

Tests are hermetic: no network, no real device, no env vars. `FakeShelly`
(`tests/fake_device.py`) satisfies `SupportsCall` and is passed directly where a
client is expected. It chunks at `MAX_FRAME = 1024`, rejects oversized `PutCode`,
and advertises `Shelly.ListMethods` the way real firmware does — keep it faithful
to the device, not convenient for the test.

`FakeShelly` has no password and must not grow one: auth is a property of the
transport, and the fake sits *below* it — `call()` has no credential channel, and
a device does not check credentials inside RPC dispatch. `rpc.py` raises
`RpcAuthError` on a 401 before any method reaches the firmware. CLI tests that
need a 401 wrap `FakeShelly` in a stub client injected over `cli.RpcClient`
(`tests/test_cli.py::stub_client_class`); the transport's own 401 edge is pinned
in `tests/test_rpc.py`. `SHELLY_PASSWORD` is deleted by an autouse fixture, so a
developer who exports it still gets CI's results.

## Secrets

`devices.yaml` holds device passwords in plaintext and is gitignored — never
commit it, never print its contents, and use `devices.example.yaml` for examples.
Device auth is HTTP digest with the username hardcoded to `admin`.

Backups never contain passwords: the device API redacts the Wi-Fi and auth
passwords, so they cannot be captured or restored. Don't add code that claims to.

Where a device password comes from, highest first: `password:` in `devices.yaml`
(that device only) → `-p`/`--ask-password` → `SHELLY_PASSWORD` → none. The last
two are one slot, the *shared* password, and fill only the devices the inventory
names none for.

- **Never add a flag that takes a password as a value.** It lands in shell history
  and in `ps` output for every user on the box. `restore --password` was removed
  for exactly this and `-p` is a bare flag for exactly this. This is why
  `read_password()` exists; it is the only place a password is read.
- A prompt happens only when `sys.stdin.isatty()`. Under cron there is nobody to
  ask, so the device fails with a non-zero exit code — it must never block.
  `getpass()` reads `/dev/tty`, not stdin, so the `isatty()` branch is what makes
  a piped password work at all; it is load-bearing, not a nicety.
- A device the inventory names a password for never triggers a prompt: a 401 there
  means the file is wrong. Prompting would cache one device's password as the
  shared one for every other device.
- No error message may interpolate a password. `auth_hint()` is the vocabulary for
  auth failures, and like every user-facing message it may only name real flags.

## Restore safety

These defaults exist to avoid bricking a device or locking the user out. Don't
relax them without being asked:

- Dry run unless `--yes`.
- `wifi`/`eth`/`cloud`/`mqtt`/`ws`/`ble` skipped unless `--include-network` — a
  restored `wifi` block would carry the redacted (empty) password.
- Scripts matched **by name** and updated in place; `Script.Create` on a device
  that already has them duplicates every script.
- Refuse on device model mismatch.

## Conventions

- Conventional Commits (`feat:`, `fix:`, `docs:`).
- `line-length = 100` (ruff), above the 88-char default. mypy runs `strict`.
- Every module keeps `from __future__ import annotations`. It is no longer needed
  for `X | None` at this floor, but it keeps annotations lazy — leave it in place
  rather than stripping it as obsolete.
- Module docstrings explain *why* the module exists; comments give rationale and
  never restate the code.
- User-facing error messages must only reference commands and flags that exist in
  `build_parser()`. Pointing at an imaginary `--force` is the same class of lie as
  a silently truncated backup.
