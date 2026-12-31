"""X11 helpers: _NET_WM_STRUT_PARTIAL top reservation and fullscreen/maximized auto-dodge."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

logger = logging.getLogger(__name__)

_HEX_WID_RE = re.compile(r"0x[0-9a-fA-F]+")
_PID_RE = re.compile(r"_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)")
_DEFAULT_POLL_S = 0.45


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_xprop(args: list[str], timeout: float = 0.8) -> Optional[str]:
    if not shutil.which("xprop"):
        return None
    try:
        proc = subprocess.run(
            ["xprop", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_cmd_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def get_window_xid(window: Gtk.Window) -> Optional[int]:
    """Return the X11 Window ID (XID) for a realized GTK 3 window, or ``None``."""
    try:
        gdk_win = window.get_window()
        if gdk_win is None:
            return None
        if "X11" not in type(gdk_win).__name__ and not hasattr(gdk_win, "get_xid"):
            return None
        if not hasattr(gdk_win, "get_xid"):
            return None
        xid = int(gdk_win.get_xid())
        return xid if xid > 0 else None
    except Exception:  # noqa: BLE001
        return None


def set_top_strut(
    window: Gtk.Window,
    height_px: int,
    *,
    monitor_x: int = 0,
    monitor_width: Optional[int] = None,
) -> bool:
    """Reserve or clear a top screen strip via ``_NET_WM_STRUT_PARTIAL`` using ``xprop``."""
    xid = get_window_xid(window)
    if xid is None or not shutil.which("xprop"):
        return False

    xid_hex = hex(xid)
    if height_px <= 0:
        _run_xprop(["-id", xid_hex, "-remove", "_NET_WM_STRUT_PARTIAL"])
        _run_xprop(["-id", xid_hex, "-remove", "_NET_WM_STRUT"])
        return True

    if monitor_width is None or monitor_width <= 0:
        display = Gdk.Display.get_default()
        if display is not None:
            mon = display.get_primary_monitor() or (
                display.get_monitor(0) if display.get_n_monitors() > 0 else None
            )
            if mon is not None:
                geo = mon.get_geometry()
                monitor_x = int(geo.x)
                monitor_width = int(geo.width)
    if not monitor_width or monitor_width <= 0:
        monitor_width = 1920

    top_start_x = max(0, int(monitor_x))
    top_end_x = max(top_start_x, top_start_x + int(monitor_width) - 1)
    h = int(height_px)
    partial_vals = f"0,0,{h},0,0,0,0,0,{top_start_x},{top_end_x},0,0"
    basic_vals = f"0,0,{h},0"

    ok1 = (
        _run_xprop(
            ["-id", xid_hex, "-f", "_NET_WM_STRUT_PARTIAL", "32c", "-set", "_NET_WM_STRUT_PARTIAL", partial_vals]
        )
        is not None
    )
    _run_xprop(["-id", xid_hex, "-f", "_NET_WM_STRUT", "32c", "-set", "_NET_WM_STRUT", basic_vals])
    return ok1


def _read_active_window_state(my_pid: str) -> str:
    """Inspect the active X11 window and return ``'fullscreen'``, ``'maximized'``, or ``'normal'``."""
    root_out = _run_xprop(["-root", "_NET_ACTIVE_WINDOW"])
    if not root_out:
        return "normal"
    match = _HEX_WID_RE.search(root_out)
    if not match:
        return "normal"
    wid = match.group(0)
    if wid in ("0x0", "0x00000000"):
        return "normal"

    info = _run_xprop(["-id", wid, "_NET_WM_PID", "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE"])
    if not info:
        return "normal"

    pid_match = _PID_RE.search(info)
    if pid_match and pid_match.group(1) == my_pid:
        return "normal"

    if any(
        tok in info
        for tok in (
            "_NET_WM_WINDOW_TYPE_DESKTOP",
            "_NET_WM_WINDOW_TYPE_DOCK",
        )
    ):
        return "normal"

    if "_NET_WM_STATE_FULLSCREEN" in info:
        return "fullscreen"
    if "_NET_WM_STATE_MAXIMIZED_VERT" in info and "_NET_WM_STATE_MAXIMIZED_HORZ" in info:
        return "maximized"
    return "normal"


class WindowStateWatcher:
    """Watches the active X11 window for fullscreen or maximized transitions."""

    def __init__(
        self,
        on_state_change: Callable[[str], None],
        poll_interval_s: float = _DEFAULT_POLL_S,
    ) -> None:
        self._on_state_change = on_state_change
        self._poll_interval_s = max(0.2, float(poll_interval_s))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_state = "normal"

    def start(self) -> bool:
        if not shutil.which("xprop") or not os.environ.get("DISPLAY"):
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="pillqube-x11-watch",
            daemon=True,
        )
        self._thread.start()
        return True

    def _loop(self) -> None:
        my_pid = str(os.getpid())
        while not self._stop_event.is_set():
            state = _read_active_window_state(my_pid)
            if state != self._last_state:
                self._last_state = state
                GLib.idle_add(lambda s=state: (self._on_state_change(s), False)[1])
            self._stop_event.wait(timeout=self._poll_interval_s)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None
