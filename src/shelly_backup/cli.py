"""Command-line interface for shelly-backup."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import textwrap
from pathlib import Path
from typing import Any

import yaml

from . import DISCLAIMER, __version__
from .backup import backup_device, verify
from .restore import restore_device
from .rpc import RpcAuthError, RpcClient, RpcError

# Read by both subcommands. The non-interactive way in: cron has no terminal to
# prompt at, and a password on the command line lands in `ps` and shell history.
ENV_VAR = "SHELLY_PASSWORD"


def load_inventory(path: Path) -> list[dict[str, Any]]:
    """Read the device inventory, or exit with a message the user can act on.

    Every failure here is someone's first five minutes with the tool, so none of
    them may surface as a traceback.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SystemExit(
            f"no inventory found at {path}\n"
            f"Create it (see devices.example.yaml) or pass --inventory PATH:\n"
            f"  devices:\n"
            f"    - name: kitchen\n"
            f"      host: 192.168.1.50"
        ) from None
    except OSError as exc:
        raise SystemExit(f"cannot read {path}: {exc}") from None

    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise SystemExit(f"{path} is not valid YAML: {exc}") from None

    if not isinstance(data, dict):
        raise SystemExit(f"{path}: expected a mapping with a 'devices:' key")

    devices: list[dict[str, Any]] = data.get("devices", [])
    if not devices:
        raise SystemExit(f"no devices defined in {path}")

    for i, dev in enumerate(devices, start=1):
        if not isinstance(dev, dict):
            raise SystemExit(f"{path}: device #{i} must be a mapping")
        missing = [key for key in ("name", "host") if key not in dev]
        if missing:
            raise SystemExit(f"{path}: device #{i} is missing {' and '.join(missing)}")
    return devices


def read_password(prompt: str) -> str:
    """Read a password without echoing it.

    getpass() reads /dev/tty rather than stdin, so on a terminal it would ignore
    a piped password and prompt for one anyway. Branching on isatty() ourselves
    is what makes a pipe a usable way to hand over a secret.
    """
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    # First line only: `pass show foo` prints the password, then its metadata.
    # rstrip("\r\n") rather than strip(): a trailing space is a legal password
    # character, and eating it would surface as a 401 nobody can diagnose.
    return sys.stdin.readline().rstrip("\r\n")


class SharedPassword:
    """The password for the devices devices.yaml doesn't name one for.

    An object rather than a value because a run asks at most once however many
    devices need it: the answer -- including the user declining to give one --
    has to outlive the device that provoked the question, and that device may
    itself go on to fail.
    """

    def __init__(self, ask: bool, env: str | None = None) -> None:
        # None means unsettled: nobody has been asked yet. "" means settled and
        # empty -- asked and declined -- which must not turn into a second ask.
        self._value: str | None = None
        if ask:
            self._value = read_password("Device password: ")
            if not self._value:
                raise SystemExit(
                    f"-p: no password given.\nSet {ENV_VAR} to supply one non-interactively."
                )
        elif env:
            self._value = env

    @property
    def known(self) -> bool:
        """True once we hold a password worth trying."""
        return bool(self._value)

    def first_try(self, device_password: str | None) -> str:
        """What to try for a device. The inventory wins; this fills the gaps."""
        return device_password or self._value or ""

    def ask(self, host: str) -> str | None:
        """Prompt, at most once per run. None: must not ask, or already have."""
        if self._value is not None or not sys.stdin.isatty():
            return None
        self._value = read_password(f"Password for admin@{host}: ")
        return self._value or None


def auth_hint(
    shared: SharedPassword, device_password: str | None = None, inventory: str = ""
) -> str:
    """Say how to supply the password, naming only flags build_parser() defines."""
    if device_password:
        return f"the password for this device in {inventory} is wrong"
    if shared.known:
        return "the password supplied is wrong"
    return f"supply the device password with -p, or set {ENV_VAR}"


def connect(
    host: str, device_password: str | None, shared: SharedPassword, timeout: float
) -> RpcClient:
    """Open a connection whose password is proven to work before anything writes.

    The probe costs one GetDeviceInfo per device and buys the thing worth having:
    auth is settled before restore_device starts applying config. A 401 raised
    once that is under way gets recorded as a failed action by restore_scripts
    rather than raised, so a retry wrapped around the restore would never fire.
    """
    client = RpcClient(host=host, password=shared.first_try(device_password), timeout=timeout)
    try:
        client.call("Shelly.GetDeviceInfo")
    except RpcAuthError:
        # A password in devices.yaml is an answer already: a 401 there means the
        # file is wrong. Prompting would paper over that -- and would cache one
        # device's password as the shared one for every other device.
        if device_password:
            raise
        retry = shared.ask(host)
        if retry is None:
            raise
        client = RpcClient(host=host, password=retry, timeout=timeout)
        client.call("Shelly.GetDeviceInfo")  # a second 401 is final
    return client


def cmd_backup(args: argparse.Namespace) -> int:
    devices = load_inventory(Path(args.inventory))
    # After load_inventory, so a missing devices.yaml fails before any prompt.
    shared = SharedPassword(args.ask_password, os.environ.get(ENV_VAR))
    outdir = Path(args.outdir)
    failures = 0

    for dev in devices:
        name = dev["name"]
        password = dev.get("password")
        print(f"\n{name} ({dev['host']})")
        try:
            client = connect(dev["host"], password, shared, args.timeout)
            manifest = backup_device(client, name, outdir)
        except RpcAuthError:  # before RpcError: it is a subclass
            hint = auth_hint(shared, password, args.inventory)
            print(f"  FAILED: authentication failed -- {hint}", file=sys.stderr)
            failures += 1
            continue
        except (RpcError, OSError) as exc:
            print(f"  FAILED: {exc}", file=sys.stderr)
            failures += 1
            continue

        n = len(manifest["scripts"])
        total = sum(s["bytes"] for s in manifest["scripts"])
        device = manifest["device"]
        print(f"  config saved ({device['model']}, fw {device['firmware']})")
        print(f"  {n} script(s), {total} bytes, all checksummed")
        for s in manifest["scripts"]:
            print(f"    [{s['id']}] {s['name']}  {s['bytes']}B  {s['sha256'][:12]}")

    print(f"\nBackup written to {outdir}")
    if failures:
        print(f"{failures} device(s) FAILED", file=sys.stderr)
    return 1 if failures else 0


def cmd_verify(args: argparse.Namespace) -> int:
    root = Path(args.backup_dir)
    dirs = [d for d in sorted(root.iterdir()) if (d / "manifest.json").exists()]
    if not dirs:
        raise SystemExit(f"no backups found under {root}")

    bad = 0
    for device_dir in dirs:
        problems = verify(device_dir)
        if problems:
            bad += 1
            print(f"{device_dir.name}: FAILED")
            for p in problems:
                print(f"  {p}")
        else:
            print(f"{device_dir.name}: OK")
    return 1 if bad else 0


def cmd_restore(args: argparse.Namespace) -> int:
    device_dir = Path(args.device_dir)

    if not args.yes:
        print("DRY RUN -- nothing will be written. Re-run with --yes to apply.\n")

    # After the banner, so a prompt never arrives before the user has been told
    # whether this run intends to write anything.
    shared = SharedPassword(args.ask_password, os.environ.get(ENV_VAR))

    try:
        client = connect(args.host, None, shared, args.timeout)
        actions = restore_device(
            client,
            device_dir,
            apply=args.yes,
            include_network=args.include_network,
            prune_scripts=args.prune_scripts,
            skip_config=args.skip_config,
        )
    except RpcAuthError:  # before RpcError: it is a subclass
        print(f"ABORTED: authentication failed -- {auth_hint(shared)}", file=sys.stderr)
        return 1
    except (RpcError, ValueError, FileNotFoundError) as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1

    print(f"Restore plan for {args.host}:")
    for action in actions:
        print(action)

    failed = [a for a in actions if a.error]
    if failed:
        print(f"\n{len(failed)} action(s) FAILED", file=sys.stderr)
        return 1
    if args.yes:
        print("\nAll actions applied and verified.")
        print("Note: passwords are not stored in backups and were not restored.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="shelly-backup",
        description="Verified local backup & restore for Shelly Gen2+ devices, scripts included.",
        epilog=(
            "examples:\n"
            "  shelly-backup backup                       back up every device in devices.yaml\n"
            "  shelly-backup backup -p                    prompt once for a shared password\n"
            "  shelly-backup verify                       re-check every backup under backups/\n"
            "  shelly-backup restore backups/kitchen --host 192.168.1.50        preview\n"
            "  shelly-backup restore backups/kitchen --host 192.168.1.50 --yes  apply\n"
            "\n"
            "environment:\n"
            f"  {ENV_VAR}    device password used when -p is not given (for cron)\n"
            "\n"
            # Hard-wrapped because RawDescriptionHelpFormatter won't reflow it.
            f"{textwrap.fill(DISCLAIMER, width=78)}"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", metavar="{backup,verify,restore}", required=True)

    b = sub.add_parser(
        "backup",
        help="back up every device in the inventory",
        description="Back up every device in the inventory to a git-friendly folder per device. "
        "Read-only on the device.",
        epilog=(
            "examples:\n"
            "  shelly-backup backup                        back up devices.yaml to backups/\n"
            "  shelly-backup backup -i home.yaml -o bk     choose the inventory and output dir\n"
            "  pass show shelly | shelly-backup backup -p  hand the password over on a pipe\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    b.add_argument(
        "-i",
        "--inventory",
        default="devices.yaml",
        metavar="FILE",
        help="device inventory YAML (default: %(default)s)",
    )
    b.add_argument(
        "-o",
        "--outdir",
        default="backups",
        metavar="DIR",
        help="directory the per-device backup folders are written to (default: %(default)s)",
    )
    b.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="per-request RPC timeout (default: %(default)s)",
    )
    b.add_argument(
        "-p",
        "--ask-password",
        action="store_true",
        help="ask for the password shared by devices without one in the inventory "
        f"(reads one line from stdin if it is a pipe). Without this flag, {ENV_VAR} "
        "is used if set.",
    )
    b.set_defaults(func=cmd_backup)

    v = sub.add_parser(
        "verify",
        help="check backups on disk against their checksums",
        description="Re-checksum every backup found under a directory. No device is contacted.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    v.add_argument(
        "backup_dir",
        nargs="?",
        default="backups",
        metavar="DIR",
        help="directory holding the per-device backup folders (default: %(default)s)",
    )
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser(
        "restore",
        help="restore one device from a backup directory",
        description="Restore one device from a backup folder. A dry run unless --yes is given.",
        epilog=(
            "examples:\n"
            "  shelly-backup restore backups/kitchen --host 192.168.1.50        preview\n"
            "  shelly-backup restore backups/kitchen --host 192.168.1.50 --yes  apply\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    r.add_argument(
        "device_dir", metavar="DIR", help="backup folder to restore, e.g. backups/kitchen"
    )
    r.add_argument("--host", required=True, metavar="IP", help="target device IP or hostname")
    r.add_argument(
        "-p",
        "--ask-password",
        action="store_true",
        help="ask for the device password (reads one line from stdin if it is a pipe). "
        f"Without this flag, {ENV_VAR} is used if set.",
    )
    r.add_argument(
        "--yes", action="store_true", help="actually apply the changes (default: dry run)"
    )
    r.add_argument(
        "--include-network",
        action="store_true",
        help="also restore wifi/eth/cloud/mqtt config (can lock you out)",
    )
    r.add_argument(
        "--prune-scripts",
        action="store_true",
        help="delete scripts on the device that aren't in the backup",
    )
    r.add_argument(
        "--skip-config", action="store_true", help="restore scripts and KVS only, not config"
    )
    r.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="per-request RPC timeout (default: %(default)s)",
    )
    r.set_defaults(func=cmd_restore)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    exit_code: int = args.func(args)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
