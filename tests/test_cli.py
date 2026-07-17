"""The CLI's two jobs that must never surface as a traceback or a hang.

Inventory loading (`shelly-backup backup` with no devices.yaml is the first
command a new user runs -- every failure below used to be a raw exception), and
password entry, where the failure modes are worse than ugly: a prompt under cron
would block a backup forever, and a password on the command line would outlive
the run in shell history.
"""

from __future__ import annotations

import getpass
import io
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_device import FakeShelly

from shelly_backup import cli
from shelly_backup.backup import backup_device
from shelly_backup.cli import build_parser, load_inventory, main
from shelly_backup.rpc import RpcAuthError

CODE = "\n".join(f"// automation line {i}" for i in range(150))


@pytest.fixture(autouse=True)
def no_ambient_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer with SHELLY_PASSWORD exported must get the same results as CI."""
    monkeypatch.delenv(cli.ENV_VAR, raising=False)


@pytest.fixture
def device() -> FakeShelly:
    d = FakeShelly()
    sid: int = d.call("Script.Create", {"name": "solar"})["id"]
    d.scripts[sid].update(code=CODE, enable=True)
    return d


def write_inventory(tmp_path: Path, devices: list[dict[str, str]]) -> Path:
    path = tmp_path / "devices.yaml"
    path.write_text(yaml.safe_dump({"devices": devices}), encoding="utf-8")
    return path


def stub_client_class(
    secrets: dict[str, str], device: FakeShelly, attempts: list[tuple[str, str]]
) -> type[Any]:
    """An RpcClient stand-in for devices whose passwords are `secrets`, keyed by host.

    Auth lives here rather than in FakeShelly because this is where the device
    checks it: rpc.py turns a 401 into RpcAuthError before any method reaches the
    firmware. A host absent from `secrets` is an open device. `attempts` records
    every (host, password) a connection was built with -- the probe-and-retry
    sequence is the whole thing under test.
    """

    class Stub:
        def __init__(self, host: str, password: str = "", timeout: float = 10.0) -> None:
            self.host = host
            self.password = password
            attempts.append((host, password))

        def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if self.password != secrets.get(self.host, ""):
                raise RpcAuthError(method, "authentication required or wrong password")
            return device.call(method, params)

    return Stub


class Tty(io.StringIO):
    """stdin attached to a terminal. getpass is patched alongside it."""

    def isatty(self) -> bool:
        return True


def attach_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", Tty())


def piped(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """stdin as a pipe. StringIO.isatty() is already False -- that is the branch."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def answer_prompts(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> list[str]:
    """Answer getpass from `answers`. Returns the list of prompts it was shown."""
    prompts: list[str] = []

    def fake_getpass(prompt: str = "", stream: Any = None) -> str:
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    return prompts


def forbid_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(prompt: str = "", stream: Any = None) -> str:
        raise AssertionError(f"prompted when it must not: {prompt!r}")

    monkeypatch.setattr(getpass, "getpass", boom)


# --- inventory loading ----------------------------------------------------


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


# --- precedence -----------------------------------------------------------


def test_inventory_password_wins_over_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    inv = write_inventory(tmp_path, [{"name": "garage", "host": "10.0.0.2", "password": "own"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class({"10.0.0.2": "own"}, device, attempts))
    monkeypatch.setenv(cli.ENV_VAR, "shared")

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.2", "own")]  # "shared" never tried


def test_shared_password_fills_devices_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.1": "shared"}, device, attempts)
    )
    monkeypatch.setenv(cli.ENV_VAR, "shared")
    forbid_prompts(monkeypatch)  # the env var means there is nothing to ask

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.1", "shared")]


def test_ask_password_beats_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.1": "typed"}, device, attempts)
    )
    monkeypatch.setenv(cli.ENV_VAR, "from-env")
    attach_tty(monkeypatch)
    answer_prompts(monkeypatch, ["typed"])

    assert main(["backup", "-p", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.1", "typed")]


def test_no_password_anywhere_tries_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    """An open device needs no auth and must not provoke a prompt."""
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class({}, device, attempts))
    forbid_prompts(monkeypatch)

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.1", "")]


# --- the lazy 401 prompt --------------------------------------------------


def test_401_on_tty_prompts_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.1": "s3cret"}, device, attempts)
    )
    attach_tty(monkeypatch)
    prompts = answer_prompts(monkeypatch, ["s3cret"])
    out = tmp_path / "out"

    assert main(["backup", "-i", str(inv), "-o", str(out)]) == 0
    assert attempts == [("10.0.0.1", ""), ("10.0.0.1", "s3cret")]
    assert len(prompts) == 1
    assert (out / "kitchen" / "manifest.json").exists()  # the backup really ran


def test_401_without_tty_fails_without_prompting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The never-hang-under-cron pin: no terminal means fail, never block."""
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.1": "s3cret"}, device, attempts)
    )
    forbid_prompts(monkeypatch)

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 1
    err = capsys.readouterr().err
    assert "-p" in err
    assert cli.ENV_VAR in err


def test_prompt_happens_once_across_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    """Device two must not repeat device one's 401 -- the answer is cached."""
    inv = write_inventory(
        tmp_path,
        [{"name": "kitchen", "host": "10.0.0.1"}, {"name": "garage", "host": "10.0.0.2"}],
    )
    secrets = {"10.0.0.1": "s3cret", "10.0.0.2": "s3cret"}
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class(secrets, device, attempts))
    attach_tty(monkeypatch)
    prompts = answer_prompts(monkeypatch, ["s3cret"])

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.1", ""), ("10.0.0.1", "s3cret"), ("10.0.0.2", "s3cret")]
    assert len(prompts) == 1


def test_declined_prompt_does_not_nag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    """Answering nothing settles the question for the whole run."""
    inv = write_inventory(
        tmp_path,
        [{"name": "kitchen", "host": "10.0.0.1"}, {"name": "garage", "host": "10.0.0.2"}],
    )
    secrets = {"10.0.0.1": "s3cret", "10.0.0.2": "s3cret"}
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class(secrets, device, attempts))
    attach_tty(monkeypatch)
    prompts = answer_prompts(monkeypatch, [""])

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 1
    assert len(prompts) == 1  # asked once, not once per device
    assert attempts == [("10.0.0.1", ""), ("10.0.0.2", "")]


def test_inventory_password_wrong_does_not_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A password in devices.yaml is an answer: a 401 means the file is wrong.

    Prompting here would cache one device's password as every other device's.
    """
    inv = write_inventory(tmp_path, [{"name": "garage", "host": "10.0.0.2", "password": "wrong"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.2": "right"}, device, attempts)
    )
    attach_tty(monkeypatch)  # a terminal is available...
    forbid_prompts(monkeypatch)  # ...and must still not be used

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 1
    assert attempts == [("10.0.0.2", "wrong")]
    assert str(inv) in capsys.readouterr().err  # names the file to fix


# --- piped stdin ----------------------------------------------------------


@pytest.mark.parametrize(
    ("piped_text", "expected"),
    [
        ("s3cret\n", "s3cret"),
        ("s3cret \n", "s3cret "),  # a trailing space is a legal password character
        ("s3cret\r\n", "s3cret"),
        ("s3cret\nmetadata: ignored\n", "s3cret"),  # `pass show` prints metadata after
        ("s3cret", "s3cret"),  # no trailing newline
    ],
    ids=["plain", "trailing-space", "crlf", "first-line-only", "no-newline"],
)
def test_piped_password_is_read_verbatim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    piped_text: str,
    expected: str,
) -> None:
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.1": expected}, device, attempts)
    )
    forbid_prompts(monkeypatch)  # a pipe must be read, not prompted past
    piped(monkeypatch, piped_text)

    assert main(["backup", "-p", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    assert attempts == [("10.0.0.1", expected)]


def test_ask_password_with_empty_stdin_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    """-p under cron with nothing on stdin must say so, not try an empty password."""
    inv = write_inventory(tmp_path, [{"name": "kitchen", "host": "10.0.0.1"}])
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class({}, device, attempts))
    piped(monkeypatch, "")

    with pytest.raises(SystemExit, match=cli.ENV_VAR):
        main(["backup", "-p", "-i", str(inv), "-o", str(tmp_path / "out")])
    assert attempts == []  # never even connected


# --- restore --------------------------------------------------------------


def test_restore_password_flag_is_gone() -> None:
    """It put the password in shell history and `ps`. -p replaced it."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["restore", "backups/kitchen", "--host", "10.0.0.9", "--password", "x"]
        )


def test_restore_ask_password_prompts_and_connects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    backup_device(device, "kitchen", tmp_path)
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.9": "s3cret"}, device, attempts)
    )
    attach_tty(monkeypatch)
    prompts = answer_prompts(monkeypatch, ["s3cret"])

    assert main(["restore", str(tmp_path / "kitchen"), "--host", "10.0.0.9", "-p"]) == 0
    assert attempts == [("10.0.0.9", "s3cret")]
    assert len(prompts) == 1


def test_restore_401_without_tty_aborts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backup_device(device, "kitchen", tmp_path)
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.9": "s3cret"}, device, attempts)
    )
    forbid_prompts(monkeypatch)

    assert main(["restore", str(tmp_path / "kitchen"), "--host", "10.0.0.9"]) == 1
    err = capsys.readouterr().err
    assert "ABORTED" in err
    assert "-p" in err
    assert cli.ENV_VAR in err


def test_restore_probe_precedes_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: FakeShelly
) -> None:
    """A restore that cannot authenticate must reach no method at all.

    Note this passes under a retry wrapped around restore_device too -- a stub
    that rejects every call cannot show the difference. What the probe actually
    buys is upstream of any test: a 401 raised once a restore is under way lands
    inside restore_scripts, whose `except RpcError` records it as a failed action
    rather than raising, so a retry there would never fire. The probe makes that
    unreachable by settling auth first.
    """
    backup_device(device, "kitchen", tmp_path)
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.9": "s3cret"}, device, attempts)
    )
    forbid_prompts(monkeypatch)
    device.calls.clear()

    assert main(["restore", str(tmp_path / "kitchen"), "--host", "10.0.0.9", "--yes"]) == 1
    assert device.calls == []  # nothing reached the device at all


# --- secrets --------------------------------------------------------------


def test_password_never_reaches_stdout_or_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inv = write_inventory(
        tmp_path,
        [
            {"name": "garage", "host": "10.0.0.2", "password": "INVENTORY-SENTINEL"},
            {"name": "kitchen", "host": "10.0.0.1"},
        ],
    )
    secrets = {"10.0.0.2": "INVENTORY-SENTINEL", "10.0.0.1": "TYPED-SENTINEL"}
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "RpcClient", stub_client_class(secrets, device, attempts))
    attach_tty(monkeypatch)
    answer_prompts(monkeypatch, ["TYPED-SENTINEL"])

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 0
    captured = capsys.readouterr()
    assert "INVENTORY-SENTINEL" not in captured.out + captured.err
    assert "TYPED-SENTINEL" not in captured.out + captured.err


def test_password_not_leaked_by_failure_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: FakeShelly,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The 401 path interpolates an RpcError -- keep the attempt out of its detail."""
    inv = write_inventory(
        tmp_path, [{"name": "garage", "host": "10.0.0.2", "password": "SENTINEL"}]
    )
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli, "RpcClient", stub_client_class({"10.0.0.2": "right"}, device, attempts)
    )
    forbid_prompts(monkeypatch)

    assert main(["backup", "-i", str(inv), "-o", str(tmp_path / "out")]) == 1
    captured = capsys.readouterr()
    assert "SENTINEL" not in captured.out + captured.err
