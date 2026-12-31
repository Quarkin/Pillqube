"""XDG autostart desktop entry management for Pillqube."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import sys

from pillqube.core import kept
from pillqube.core.constants import APP_NAME

logger = logging.getLogger(__name__)

_DESKTOP_FILENAME = "pillqube.desktop"
_EXEC_SPECIAL_RE = re.compile(r'([ \t\n"\'\\><~|&;$*?#()`])')


def _xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if raw and os.path.isabs(raw):
        return Path(raw)
    return Path.home() / ".config"


def desktop_entry_path() -> Path:
    """Return the path to Pillqube's ``~/.config/autostart/pillqube.desktop`` file."""
    return _xdg_config_home() / "autostart" / _DESKTOP_FILENAME


def _repo_root() -> Path:
    # pillqube/platform/autostart.py -> platform -> pillqube -> repository root
    return Path(__file__).resolve().parent.parent.parent


def _exec_quote(arg: str) -> str:
    """Quote an argument according to the freedesktop Desktop Entry Exec spec."""
    if not arg:
        return '""'
    if not _EXEC_SPECIAL_RE.search(arg):
        return arg
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _escape_desktop_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "").replace("\r", "")


def build_desktop_entry(enabled: bool = True) -> str:
    """Build the contents of ``pillqube.desktop`` for the current Python installation."""
    python_bin = sys.executable or "python3"
    exec_line = f"{_exec_quote(python_bin)} -m pillqube.main"
    root_dir = _escape_desktop_value(str(_repo_root()))
    flag = "true" if enabled else "false"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        "Comment=Lightweight floating desktop island for Linux\n"
        f"Exec={exec_line}\n"
        f"Path={root_dir}\n"
        "Icon=view-grid-symbolic\n"
        "Terminal=false\n"
        "Categories=Utility;DesktopSettings;\n"
        "StartupNotify=false\n"
        f"X-GNOME-Autostart-enabled={flag}\n"
    )


def is_enabled() -> bool:
    """Return True if the autostart entry exists and is enabled."""
    path = desktop_entry_path()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("hidden="):
            if stripped.split("=", 1)[1].strip().lower() == "true":
                return False
        if stripped.lower().startswith("x-gnome-autostart-enabled="):
            return stripped.split("=", 1)[1].strip().lower() == "true"
    return True


def set_enabled(enabled: bool) -> bool:
    """Create/enable or remove the user's XDG autostart entry for Pillqube."""
    path = desktop_entry_path()
    if enabled:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            content = build_desktop_entry(enabled=True)
            kept.write_plain(path, content.encode("utf-8"))
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass
            return True
        except OSError as exc:
            logger.debug("could not write autostart entry %s: %s", path, exc)
            return False

    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.debug("could not remove autostart entry %s: %s", path, exc)
        return False


def sync_with_config(want_enabled: bool) -> bool:
    """Align the autostart desktop entry with ``config.toml`` if they differ."""
    if is_enabled() == want_enabled:
        return True
    return set_enabled(want_enabled)
