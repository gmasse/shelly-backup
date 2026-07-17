---
name: chunk-safety-review
description: Audit changes to the RPC/script-transfer path for the silent-truncation and swallowed-error bugs this project exists to prevent. Use when reviewing or before committing changes to rpc.py, scripts.py, backup.py, restore.py, or fake_device.py.
---

Review the current diff (`git diff` plus staged and untracked changes) against the
guarantees this project is built on. Every finding must cite `file:line`.

Report only real defects. If the diff doesn't touch the transfer path, say so and stop.

## 1. Truncation on read

- Does `get_code()` still loop until `left <= 0`? A single `Script.GetCode` call
  returns a well-formed *prefix* — the response looks valid, so this bug is
  invisible without the loop.
- Is the stall guard intact (`left > 0` but zero bytes returned must raise, not
  spin forever)?
- Are offsets still counted in **bytes**? Are chunks accumulated as raw bytes and
  decoded **once at the end**? Per-chunk `.decode()` corrupts multi-byte
  characters split across a boundary.

## 2. Truncation on write

- First `Script.PutCode` chunk `append=false`, all later chunks `append=true`?
  An all-`append=true` sequence concatenates onto existing code; an
  all-`append=false` sequence leaves only the final chunk.
- Is the post-write readback + SHA-256 comparison still present and still raising
  on mismatch? Removing it is what makes a half-written script report success.
- Is `CHUNK_BYTES <= 1024`?

## 3. Swallowed errors

- Any new `except` that logs-and-continues, returns a default, or drops an
  `RpcError` on the transfer path? The project rule is: never swallow an error.
- Do failures still reach a non-zero exit code?

## 4. Test integrity

- Do `test_naive_single_call_truncates` and `test_naive_single_put_is_rejected`
  still fail against a naive implementation? They pin the upstream bug on
  purpose — weakening or deleting them removes the guard rail.
- Does `FakeShelly` still chunk at `MAX_FRAME` and reject oversized `PutCode`?
  It must stay faithful to real firmware, not convenient for tests.

## 5. Restore safety gates

Confirm still-default: dry run without `--yes`; network components skipped
without `--include-network`; scripts matched by name; model mismatch refused.

## Verify

Run the suite and report the result:

```bash
pytest -v
```
