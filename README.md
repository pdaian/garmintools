# Garmin Sync

Minimal Linux Garmin watch sync utility under GPLv3.

## What it does

- Registers a Garmin watch with `bluetoothctl`
- Connects to known watches when they are nearby
- Polls common Linux mount locations for Garmin storage
- Mirrors Garmin data folders into a local destination directory

The sync path is filesystem-based. In practice, the watch must expose data through a mounted USB or MTP filesystem for file sync to occur.

## Requirements

- Python 3.10+
- `bluetoothctl`
- `rsync` recommended for fast mirrored sync

## Usage

Initialize a destination:

```bash
./garmin_sync.py init ~/garmin-data
```

Scan for nearby Garmin watches:

```bash
./garmin_sync.py scan
```

Register and trust a watch:

```bash
./garmin_sync.py register --pattern Garmin
```

Connect to a saved watch:

```bash
./garmin_sync.py connect --mac AA:BB:CC:DD:EE:FF
```

Run one sync pass against mounted Garmin storage:

```bash
./garmin_sync.py sync-once
```

Run the continuous daemon:

```bash
./garmin_sync.py daemon --poll-seconds 15
```

## Notes

- Configuration is stored at `~/.config/garmin-sync/config.json`
- Synced device data is grouped under the configured destination
- If `rsync` is unavailable, the script falls back to Python file copying
