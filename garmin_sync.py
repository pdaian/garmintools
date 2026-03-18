#!/usr/bin/env python3
"""
Garmin watch registration and filesystem sync daemon for Linux.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


CONFIG_DIR = Path.home() / ".config" / "garmin-sync"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "config.json"
DEFAULT_DEVICE_PATTERN = "Garmin"
DEFAULT_POLL_SECONDS = 15
DEFAULT_SOURCE_PATTERNS = (
    "GARMIN",
    "Garmin",
    "garmin",
)
SYNCABLE_SUBDIRS = (
    "Activity",
    "Apps",
    "Courses",
    "Locations",
    "Monitor",
    "NewFiles",
    "RemoteSW",
    "Settings",
    "Sports",
    "Workouts",
)


class GarminSyncError(RuntimeError):
    pass


@dataclass
class Device:
    mac: str
    name: str


@dataclass
class Config:
    destination: str
    devices: list[Device]
    source_patterns: list[str]

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.exists():
            return cls(destination="", devices=[], source_patterns=list(DEFAULT_SOURCE_PATTERNS))

        data = json.loads(path.read_text(encoding="utf-8"))
        devices = [Device(**item) for item in data.get("devices", [])]
        source_patterns = data.get("source_patterns") or list(DEFAULT_SOURCE_PATTERNS)
        return cls(
            destination=data.get("destination", ""),
            devices=devices,
            source_patterns=source_patterns,
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "destination": self.destination,
            "devices": [asdict(device) for device in self.devices],
            "source_patterns": self.source_patterns,
        }
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def ensure_device(self, device: Device) -> None:
        for current in self.devices:
            if current.mac == device.mac:
                current.name = device.name
                return
        self.devices.append(device)


def run_command(args: list[str], check: bool = True) -> str:
    try:
        result = subprocess.run(
            args,
            check=check,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise GarminSyncError(f"required command not found: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() or exc.stdout.strip()
        raise GarminSyncError(f"command failed ({' '.join(args)}): {stderr}") from exc

    return result.stdout.strip()


def require_destination(path: str) -> Path:
    if not path:
        raise GarminSyncError("destination directory is not configured")
    destination = Path(path).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def bluetooth_scan(timeout: int, pattern: str) -> list[Device]:
    try:
        scan = subprocess.Popen(
            ["bluetoothctl", "--timeout", str(timeout), "scan", "on"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except FileNotFoundError as exc:
        raise GarminSyncError("required command not found: bluetoothctl") from exc
    try:
        scan.wait(timeout=timeout + 2)
    except subprocess.TimeoutExpired:
        scan.kill()
        scan.wait(timeout=2)

    devices_output = run_command(["bluetoothctl", "devices"])
    devices: list[Device] = []
    for line in devices_output.splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) < 3 or parts[0] != "Device":
            continue
        mac = parts[1].upper()
        name = parts[2].strip()
        if pattern.lower() in name.lower():
            devices.append(Device(mac=mac, name=name))
    return devices


def bluetooth_action(mac: str, action: str) -> None:
    run_command(["bluetoothctl", action, mac])


def info_for_device(mac: str) -> str:
    return run_command(["bluetoothctl", "info", mac], check=False)


def device_is_connected(mac: str) -> bool:
    info = info_for_device(mac)
    return "Connected: yes" in info


def connect_device(device: Device) -> None:
    bluetooth_action(device.mac, "trust")
    bluetooth_action(device.mac, "pair")
    bluetooth_action(device.mac, "connect")


def iter_mount_points() -> Iterable[Path]:
    roots = (
        Path("/media"),
        Path("/mnt"),
        Path("/run/media"),
        Path("/run/user") / str(os.getuid()) / "gvfs",
    )

    for root in roots:
        if not root.is_dir():
            continue
        yield root
        try:
            first_level = [entry for entry in root.iterdir() if entry.is_dir()]
        except PermissionError:
            continue
        for child in first_level:
            yield child
            try:
                for grandchild in child.iterdir():
                    if grandchild.is_dir():
                        yield grandchild
            except PermissionError:
                continue


def find_garmin_sources(source_patterns: list[str]) -> list[Path]:
    matches: list[Path] = []
    normalized_patterns = [pattern.lower() for pattern in source_patterns]
    for path in iter_mount_points():
        name = path.name.lower()
        if any(pattern in name for pattern in normalized_patterns):
            matches.append(path)
            continue
        for subdir in ("GARMIN", "Garmin"):
            garmin_dir = path / subdir
            if garmin_dir.is_dir():
                matches.append(garmin_dir)
    deduped = []
    seen = set()
    for item in matches:
        resolved = item.resolve()
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(resolved)
    return deduped


def sync_tree(source: Path, destination: Path) -> bool:
    if shutil.which("rsync"):
        args = [
            "rsync",
            "-a",
            "--delete",
            f"{source}/",
            f"{destination}/",
        ]
        run_command(args)
        return True

    copied = False
    destination.mkdir(parents=True, exist_ok=True)
    for current_root, dirnames, filenames in os.walk(source):
        current_root_path = Path(current_root)
        relative = current_root_path.relative_to(source)
        target_root = destination / relative
        target_root.mkdir(parents=True, exist_ok=True)
        for dirname in dirnames:
            (target_root / dirname).mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src = current_root_path / filename
            dst = target_root / filename
            shutil.copy2(src, dst)
            copied = True
    return copied


def sync_source(source: Path, destination_root: Path) -> bool:
    device_name = source.parent.name if source.name in {"GARMIN", "Garmin"} else source.name
    safe_name = "".join(char if char.isalnum() or char in "-._" else "_" for char in device_name) or "device"
    target_base = destination_root / safe_name
    target_base.mkdir(parents=True, exist_ok=True)

    synced = False
    for subdir_name in SYNCABLE_SUBDIRS:
        source_subdir = source / subdir_name
        if source_subdir.is_dir():
            target_subdir = target_base / subdir_name
            sync_tree(source_subdir, target_subdir)
            synced = True

    manifest = {
        "source": str(source),
        "synced_at": int(time.time()),
        "subdirectories": [name for name in SYNCABLE_SUBDIRS if (source / name).is_dir()],
    }
    (target_base / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return synced


def sync_once(config: Config) -> int:
    destination = require_destination(config.destination)
    sources = find_garmin_sources(config.source_patterns)
    if not sources:
        return 0

    synced_count = 0
    for source in sources:
        if sync_source(source, destination):
            synced_count += 1
    return synced_count


def cmd_init(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    config.destination = str(Path(args.destination).expanduser())
    if args.pattern:
        config.source_patterns = list(dict.fromkeys([*config.source_patterns, args.pattern]))
    config.save(args.config)
    print(f"configured destination: {config.destination}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    devices = bluetooth_scan(args.timeout, args.pattern)
    for device in devices:
        print(f"{device.mac}\t{device.name}")
    return 0


def resolve_device(config: Config, mac: str | None, name_pattern: str | None, timeout: int) -> Device:
    if mac:
        mac_upper = mac.upper()
        for device in config.devices:
            if device.mac == mac_upper:
                return device
        info = info_for_device(mac_upper)
        name = mac_upper
        for line in info.splitlines():
            if line.strip().startswith("Name:"):
                name = line.split(":", 1)[1].strip()
                break
        return Device(mac=mac_upper, name=name)

    pattern = name_pattern or DEFAULT_DEVICE_PATTERN
    devices = bluetooth_scan(timeout, pattern)
    if not devices:
        raise GarminSyncError(f"no Bluetooth devices found matching pattern: {pattern}")
    if len(devices) > 1:
        names = ", ".join(f"{device.name} ({device.mac})" for device in devices)
        raise GarminSyncError(f"multiple matching devices found; specify --mac explicitly: {names}")
    return devices[0]


def cmd_register(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    device = resolve_device(config, args.mac, args.pattern, args.timeout)
    connect_device(device)
    config.ensure_device(device)
    config.save(args.config)
    print(f"registered {device.name} ({device.mac})")
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    device = resolve_device(config, args.mac, args.pattern, args.timeout)
    bluetooth_action(device.mac, "connect")
    print(f"connected {device.name} ({device.mac})")
    return 0


def cmd_sync_once(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    count = sync_once(config)
    print(f"synced {count} source(s)")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    destination = require_destination(config.destination)
    seen_sync_targets: set[str] = set()

    while True:
        for device in config.devices:
            try:
                if not device_is_connected(device.mac):
                    bluetooth_action(device.mac, "connect")
            except GarminSyncError as exc:
                print(f"connect warning for {device.mac}: {exc}", file=sys.stderr)

        try:
            sources = find_garmin_sources(config.source_patterns)
            current_targets = {str(path) for path in sources}
            for source in sources:
                should_sync = str(source) not in seen_sync_targets or args.resync_always
                if should_sync:
                    sync_source(source, destination)
            seen_sync_targets = current_targets
        except GarminSyncError as exc:
            print(f"sync warning: {exc}", file=sys.stderr)

        time.sleep(args.poll_seconds)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Register Garmin watches over Bluetooth and sync mounted Garmin data to a local directory.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"configuration file path (default: {DEFAULT_CONFIG_PATH})",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="set the local sync destination")
    init_parser.add_argument("destination", help="directory where Garmin data will be mirrored")
    init_parser.add_argument("--pattern", help="additional source name pattern to detect mounted devices")
    init_parser.set_defaults(func=cmd_init)

    scan_parser = subparsers.add_parser("scan", help="scan for Garmin Bluetooth devices")
    scan_parser.add_argument("--pattern", default=DEFAULT_DEVICE_PATTERN, help="Bluetooth device name pattern")
    scan_parser.add_argument("--timeout", type=int, default=15, help="scan timeout in seconds")
    scan_parser.set_defaults(func=cmd_scan)

    register_parser = subparsers.add_parser("register", help="pair, trust, connect, and save a watch")
    register_parser.add_argument("--mac", help="explicit Bluetooth MAC address")
    register_parser.add_argument("--pattern", help="name pattern used when scanning for the watch")
    register_parser.add_argument("--timeout", type=int, default=15, help="scan timeout in seconds")
    register_parser.set_defaults(func=cmd_register)

    connect_parser = subparsers.add_parser("connect", help="connect to a previously registered watch")
    connect_parser.add_argument("--mac", help="explicit Bluetooth MAC address")
    connect_parser.add_argument("--pattern", help="name pattern used when scanning for the watch")
    connect_parser.add_argument("--timeout", type=int, default=15, help="scan timeout in seconds")
    connect_parser.set_defaults(func=cmd_connect)

    sync_once_parser = subparsers.add_parser("sync-once", help="sync currently mounted Garmin data")
    sync_once_parser.set_defaults(func=cmd_sync_once)

    daemon_parser = subparsers.add_parser("daemon", help="continuously connect to watches and sync mounted data")
    daemon_parser.add_argument(
        "--poll-seconds",
        type=int,
        default=DEFAULT_POLL_SECONDS,
        help=f"poll interval in seconds (default: {DEFAULT_POLL_SECONDS})",
    )
    daemon_parser.add_argument(
        "--resync-always",
        action="store_true",
        help="sync on every poll instead of only when a new mount target appears",
    )
    daemon_parser.set_defaults(func=cmd_daemon)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except GarminSyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
