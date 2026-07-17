"""Command-line interface for shelly-backup."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import yaml

from . import DISCLAIMER, __version__
from .backup import backup_device, verify
from .restore import restore_device
from .rpc import RpcClient, RpcError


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


def client_for(dev: dict[str, Any], timeout: float) -> RpcClient:
    return RpcClient(host=dev["host"], password=dev.get("password", ""), timeout=timeout)


def cmd_backup(args: argparse.Namespace) -> int:
    devices = load_inventory(Path(args.inventory))
    outdir = Path(args.outdir)
    failures = 0

    for dev in devices:
        name = dev["name"]
        print(f"\n{name} ({dev['host']})")
        try:
            manifest = backup_device(client_for(dev, args.timeout), name, outdir)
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
    client = RpcClient(host=args.host, password=args.password, timeout=args.timeout)

    if not args.yes:
        print("DRY RUN -- nothing will be written. Re-run with --yes to apply.\n")

    try:
        actions = restore_device(
            client,
            device_dir,
            apply=args.yes,
            include_network=args.include_network,
            prune_scripts=args.prune_scripts,
            skip_config=args.skip_config,
        )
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
        epilog=DISCLAIMER,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backup", help="back up every device in the inventory")
    b.add_argument("-i", "--inventory", default="devices.yaml")
    b.add_argument("-o", "--outdir", default="backups")
    b.add_argument("--timeout", type=float, default=10.0)
    b.set_defaults(func=cmd_backup)

    v = sub.add_parser("verify", help="check backups on disk against their checksums")
    v.add_argument("backup_dir", nargs="?", default="backups")
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser("restore", help="restore one device from a backup directory")
    r.add_argument("device_dir", help="e.g. backups/kitchen")
    r.add_argument("--host", required=True, help="target device IP")
    r.add_argument("--password", default="")
    r.add_argument("--yes", action="store_true", help="actually apply (default: dry run)")
    r.add_argument(
        "--include-network",
        action="store_true",
        help="also restore wifi/eth/cloud/mqtt (can lock you out)",
    )
    r.add_argument(
        "--prune-scripts",
        action="store_true",
        help="delete scripts on the device that aren't in the backup",
    )
    r.add_argument("--skip-config", action="store_true", help="restore scripts/KVS only")
    r.add_argument("--timeout", type=float, default=10.0)
    r.set_defaults(func=cmd_restore)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    exit_code: int = args.func(args)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
