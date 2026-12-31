"""Application-wide constants and panel identifiers for Pillqube."""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path

APP_NAME = "Pillqube"
APP_SLUG = "pillqube"
APP_VERSION = "0.1.0"

# Standard XDG paths on Linux; override via environment vars for portable runs.
_xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
_xdg_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")

CONFIG_DIR = Path(os.environ.get("PILLQUBE_CONFIG_DIR") or _xdg_config / APP_SLUG)
DATA_DIR = Path(os.environ.get("PILLQUBE_DATA_DIR") or _xdg_data / APP_SLUG)
CONFIG_FILE = CONFIG_DIR / "config.toml"
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
BACKUP_BEFORE_RESTORE_DIR = DATA_DIR / "before-restore"
RESTORE_STAGING_FILE = DATA_DIR / "restore.json"

# Timing & sizing defaults (seconds / pixels)
REST_DELAY_SECONDS = 15
PANEL_SETTLE_MS = 180
OPEN_WIDTH_MIN = 520
OPEN_WIDTH_DEFAULT = 620
TOP_MARGIN_PX = 8
CLOSED_CLOCK_SIZE_MIN = 100
CLOSED_CLOCK_SIZE_MAX = 150
OPACITY_MIN = 20
OPACITY_MAX = 100
MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap
MAX_BACKUPS_KEPT = 5
SCREENTIME_ACTIVE_DAYS = 14
SCREENTIME_POLL_SECONDS = 5

# Raise PANELS_VERSION when appending new tabs to LATER_PANELS so existing
# configs pick them up once without overwriting custom panel ordering.
PANELS_VERSION = 1


class PanelId(str, Enum):
    MUSIC = "music"
    CONTROLS = "controls"
    NOTIFICATIONS = "notifications"
    CLIPBOARD = "clipboard"
    CALENDAR = "calendar"
    TODO = "todo"
    NOTES = "notes"
    SHELF = "shelf"
    TASKMGR = "taskmgr"
    SCREENTIME = "screentime"
    TOOLS = "tools"
    WIDGETS = "widgets"
    WALLPAPER = "wallpaper"
    SEARCH = "search"
    AI = "ai"


PANEL_META: dict[PanelId, tuple[str, str]] = {
    PanelId.MUSIC: ("Music", "audio-x-generic-symbolic"),
    PanelId.CONTROLS: ("Controls", "preferences-system-symbolic"),
    PanelId.NOTIFICATIONS: ("Notifications", "preferences-system-notifications-symbolic"),
    PanelId.CLIPBOARD: ("Clipboard", "edit-paste-symbolic"),
    PanelId.CALENDAR: ("Calendar", "x-office-calendar-symbolic"),
    PanelId.TODO: ("Todo", "emblem-ok-symbolic"),
    PanelId.NOTES: ("Notes", "accessories-text-editor-symbolic"),
    PanelId.SHELF: ("Shelf", "folder-symbolic"),
    PanelId.TASKMGR: ("System", "utilities-system-monitor-symbolic"),
    PanelId.SCREENTIME: ("Screen Time", "preferences-system-time-symbolic"),
    PanelId.TOOLS: ("Tools", "applications-utilities-symbolic"),
    PanelId.WIDGETS: ("Widgets", "view-grid-symbolic"),
    PanelId.WALLPAPER: ("Wallpaper", "preferences-desktop-wallpaper-symbolic"),
    PanelId.SEARCH: ("Search", "system-search-symbolic"),
    PanelId.AI: ("AI", "dialog-question-symbolic"),
}

DEFAULT_PANELS: list[PanelId] = [
    PanelId.MUSIC,
    PanelId.CONTROLS,
    PanelId.CALENDAR,
    PanelId.TODO,
    PanelId.NOTES,
    PanelId.CLIPBOARD,
    PanelId.SHELF,
    PanelId.TASKMGR,
    PanelId.TOOLS,
]

LATER_PANELS: list[PanelId] = []


def ensure_dirs() -> None:
    """Create config and data directories with private user-only permissions."""
    for folder in (CONFIG_DIR, DATA_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
