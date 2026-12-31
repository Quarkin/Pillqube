# Pillqube
Your desktop, in a nutshell.

A lightweight, native Linux Dynamic-Island-style floating pill and desktop companion built with **Python 3** and **GTK 3** for **Linux Mint Cinnamon (X11)**.

> **Status:** Early development (`v0.1.0`). Modules are being added step by step; `main.py` will be added right after the core configuration and storage layers.

## Features (Planned & In Progress)

- **Floating Island Shell** — Borderless top-center glass pill with RGBA transparency, clock, hover/click expand, adjustable opacity, multi-monitor follow, and lazy tabs that pause when closed.
- **Music & Quick Controls** — Now playing, playback controls, and volume/system toggles via MPRIS (`playerctl`) and PulseAudio/PipeWire (`pactl`).
- **Productivity** — Calendar (iCalendar) with reminders, todo checklist, quick notes, clipboard history with pins, and a drag-and-drop file shelf (stores file paths only; never copies, moves, or deletes originals).
- **System & Utilities** — Lightweight CPU/RAM/system readout (`psutil`), local screen time tracker (app name and minutes only), and quick capture/utility tools.
- **Optional Extras** — Widgets, wallpaper controls, quick search, and AI shortcuts.

## Requirements

- Linux desktop with an X11 composited session (targeted at **Linux Mint Cinnamon**)
- **Python 3.11+** (uses the built-in `tomllib` module)

Install system dependencies on Linux Mint / Ubuntu / Debian:

```bash
sudo apt update && sudo apt install -y \
  python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 \
  playerctl pulseaudio-utils python3-psutil
```

## Project Layout

```text
.
├── README.md
├── main.py                  # (upcoming) GTK app entry point & floating pill shell
└── pillqube/
    ├── __init__.py
    ├── core/
    │   ├── __init__.py
    │   ├── constants.py     # App metadata, XDG paths, limits, and panel registry
    │   ├── config.py        # (upcoming) TOML configuration loader
    │   └── storage.py       # (upcoming) Atomic JSON persistence & backups
    └── panels/
        ├── __init__.py
        └── base.py          # Shared lazy panel lifecycle & background worker helper
```

## Configuration & Data Storage

PILLQUBE follows standard Linux XDG directories:

| Purpose | Default Path | Environment Override |
| :--- | :--- | :--- |
| Config file | `~/.config/pillqube/config.toml` | `PILLQUBE_CONFIG_DIR` |
| App data | `~/.local/share/pillqube/` | `PILLQUBE_DATA_DIR` |
| Screenshots | `~/.local/share/pillqube/screenshots/` | Uses `PILLQUBE_DATA_DIR` |
| Backups | `~/.local/share/pillqube/before-restore/` | Uses `PILLQUBE_DATA_DIR` |

Config and data directories are created with user-only permissions (`0700`).

## Design Principles

- **Lightweight by default** — Single GTK UI thread; slow work runs in daemon worker threads and reports back via `GLib.idle_add`. Closed tabs stop polling and release idle resources.
- **Safe local persistence** — Atomic writes prevent half-written JSON files; invalid config edits fall back to the last valid values.
- **Privacy first** — No telemetry and no background network requests unless a feature explicitly requires them. Screen time records only application names and duration in minutes.

## Running

Once `main.py` and the core modules are in place:

```bash
python3 main.py
```

## License

Add your preferred `LICENSE` file to the root of this repository before distributing PILLQUBE publicly.
