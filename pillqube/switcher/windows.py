"""X11 MRU window enumeration, icon caching, activation, and closing for the switcher."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib, Gtk

logger = logging.getLogger(__name__)

_WID_RE = re.compile(r"^(?:0x[0-9a-fA-F]+|\d+)$")
_HEX_LIST_RE = re.compile(r"0x[0-9a-fA-F]+")
_SKIP_WINDOW_TYPES: tuple[str, ...] = (
    "_NET_WM_WINDOW_TYPE_DESKTOP",
    "_NET_WM_WINDOW_TYPE_DOCK",
    "_NET_WM_WINDOW_TYPE_SPLASH",
    "_NET_WM_WINDOW_TYPE_NOTIFICATION",
    "_NET_WM_WINDOW_TYPE_MENU",
    "_NET_WM_WINDOW_TYPE_TOOLTIP",
)
_SPLIT_TOKEN_RE = re.compile(r"[\s\-_.\/]+")
_MAX_WINDOWS = 40
_MAX_TYPE_PROBES = 30
_APP_INDEX_TTL_S = 30.0
_ICON_SIZE_PX = 64
_CMD_TIMEOUT_S = 0.8


@dataclass(frozen=True)
class SwitcherWindow:
    """Single open X11 application window entry shown in the carousel."""

    wid: str
    wid_int: int
    title: str
    app_name: str
    wm_class: str
    pid: str
    minimized: bool = False
    icon: Optional[GdkPixbuf.Pixbuf] = None


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = _CMD_TIMEOUT_S) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_cmd_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return (False, "")
    return (proc.returncode == 0, proc.stdout)


def _norm_wid(wid: str) -> Optional[int]:
    raw = wid.strip().lower()
    if not _WID_RE.fullmatch(raw):
        return None
    try:
        val = int(raw, 16) if raw.startswith("0x") else int(raw, 10)
        return val if val > 0 else None
    except ValueError:
        return None


def _read_stacking_mru() -> list[int]:
    """Return X11 window IDs in most-recently-used order (topmost/focused first)."""
    if not shutil.which("xprop"):
        return []
    ok, out = _run_cmd(["xprop", "-root", "_NET_CLIENT_LIST_STACKING"])
    if not ok:
        return []
    ids: list[int] = []
    for raw in _HEX_LIST_RE.findall(out):
        val = _norm_wid(raw)
        if val is not None:
            ids.append(val)
    # _NET_CLIENT_LIST_STACKING is bottom-to-top; reverse for MRU order.
    ids.reverse()
    return ids


def _probe_type_and_minimized(wid: str) -> tuple[bool, bool]:
    """Return ``(keep_window, is_minimized)`` for an X11 window ID."""
    if not shutil.which("xprop"):
        return (True, False)
    ok, out = _run_cmd(["xprop", "-id", wid, "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE"])
    if not ok:
        return (True, False)
    if any(tok in out for tok in _SKIP_WINDOW_TYPES):
        return (False, False)
    minimized = "_NET_WM_STATE_HIDDEN" in out
    return (True, minimized)


def _pretty_app_name(wm_class: str, title: str, matched_name: Optional[str]) -> str:
    if matched_name:
        return matched_name
    parts = [p.strip() for p in wm_class.split(".") if p.strip()]
    if parts:
        # wmctrl reports "instance.Class"; the class part is usually cleaner.
        chosen = parts[-1]
        if chosen.lower() == chosen and len(chosen) > 2:
            return chosen.replace("-", " ").replace("_", " ").title()
        return chosen.replace("-", " ")
    if title:
        return title.split(" - ")[-1].strip()[:24]
    return "Window"


class _IconResolver:
    """Caches desktop app metadata and rendered pixbufs for fast Alt+Tab opening."""

    def __init__(self) -> None:
        self._index_at: float = 0.0
        self._app_map: dict[str, tuple[str, Optional[Gio.Icon]]] = {}
        self._pixbuf_cache: dict[str, Optional[GdkPixbuf.Pixbuf]] = {}

    def _ensure_index(self) -> None:
        now = time.monotonic()
        if self._app_map and (now - self._index_at) < _APP_INDEX_TTL_S:
            return
        self._index_at = now
        mapping: dict[str, tuple[str, Optional[Gio.Icon]]] = {}
        try:
            all_apps = Gio.AppInfo.get_all()
        except Exception:  # noqa: BLE001
            return

        for info in all_apps:
            try:
                name = (info.get_name() or "").strip()
                if not name:
                    continue
                gicon = info.get_icon()
                keys: set[str] = set()
                desktop_id = (info.get_id() or "").lower()
                if desktop_id.endswith(".desktop"):
                    stem = desktop_id[:-8]
                    keys.add(stem)
                    tail = stem.rsplit(".", 1)[-1]
                    if len(tail) >= 2:
                        keys.add(tail)
                exe = info.get_executable() or ""
                if exe:
                    keys.add(Path(exe).name.lower())
                if isinstance(info, Gio.DesktopAppInfo):
                    startup_cls = (info.get_string("StartupWMClass") or "").strip().lower()
                    if startup_cls:
                        keys.add(startup_cls)
                keys.add(name.lower())

                prefer = bool(info.should_show())
                for key in keys:
                    if not key:
                        continue
                    if key not in mapping or prefer:
                        mapping[key] = (name, gicon)
            except Exception:  # noqa: BLE001
                continue
        self._app_map = mapping

    def _load_gicon(self, gicon: Optional[Gio.Icon]) -> Optional[GdkPixbuf.Pixbuf]:
        if gicon is None:
            return None
        theme = Gtk.IconTheme.get_default()
        if theme is None:
            return None
        try:
            icon_info = theme.lookup_by_gicon(
                gicon, _ICON_SIZE_PX, Gtk.IconLookupFlags.FORCE_SIZE
            )
            if icon_info is not None:
                return icon_info.load_icon()
        except GLib.Error:
            return None
        return None

    def _load_named_icon(self, icon_name: str) -> Optional[GdkPixbuf.Pixbuf]:
        theme = Gtk.IconTheme.get_default()
        if theme is None or not icon_name:
            return None
        try:
            icon_info = theme.lookup_icon(
                icon_name, _ICON_SIZE_PX, Gtk.IconLookupFlags.FORCE_SIZE
            )
            if icon_info is not None:
                return icon_info.load_icon()
        except GLib.Error:
            return None
        return None

    def resolve(self, wm_class: str) -> tuple[Optional[str], Optional[GdkPixbuf.Pixbuf]]:
        """Return ``(friendly_app_name_or_none, pixbuf_or_none)`` for ``wm_class``."""
        self._ensure_index()
        cls_clean = wm_class.strip()
        if not cls_clean:
            return (None, None)

        low = cls_clean.lower()
        parts = [p for p in cls_clean.split(".") if p]
        candidates: list[str] = [low]
        for part in reversed(parts):
            p_low = part.lower()
            if p_low not in candidates:
                candidates.append(p_low)
        for tok in _SPLIT_TOKEN_RE.split(low):
            if len(tok) >= 3 and tok not in candidates:
                candidates.append(tok)

        matched_name: Optional[str] = None
        matched_gicon: Optional[Gio.Icon] = None
        for cand in candidates:
            hit = self._app_map.get(cand)
            if hit is not None:
                matched_name, matched_gicon = hit
                break

        if low in self._pixbuf_cache:
            return (matched_name, self._pixbuf_cache[low])

        pb = self._load_gicon(matched_gicon)
        if pb is None:
            for cand in candidates:
                pb = self._load_named_icon(cand)
                if pb is not None:
                    break

        if len(self._pixbuf_cache) > 120:
            self._pixbuf_cache.clear()
        self._pixbuf_cache[low] = pb
        return (matched_name, pb)

    def clear_pixbufs(self) -> None:
        self._pixbuf_cache.clear()


_ICON_RESOLVER = _IconResolver()


def clear_icon_cache() -> None:
    _ICON_RESOLVER.clear_pixbufs()


def list_windows() -> list[SwitcherWindow]:
    """Enumerate open X11 application windows sorted in MRU order."""
    my_pid = str(os.getpid())
    raw_entries: list[tuple[str, int, str, str, str]] = []  # (wid, wid_int, pid, wm_class, title)

    if shutil.which("wmctrl"):
        ok, out = _run_cmd(["wmctrl", "-lpx"])
        if ok:
            for line in out.splitlines():
                parts = line.split(None, 5)
                if len(parts) < 5:
                    continue
                wid, _desk, pid, wm_class = parts[0], parts[1], parts[2], parts[3]
                title = parts[5].strip() if len(parts) >= 6 else ""
                if pid == my_pid:
                    continue
                wid_int = _norm_wid(wid)
                if wid_int is None:
                    continue
                raw_entries.append((wid, wid_int, pid, wm_class, title))

    if not raw_entries and shutil.which("xdotool"):
        ok, out = _run_cmd(["xdotool", "search", "--onlyvisible", "--class", "."])
        if ok:
            for raw_wid in out.splitlines()[:_MAX_WINDOWS]:
                wid = raw_wid.strip()
                wid_int = _norm_wid(wid)
                if wid_int is None:
                    continue
                ok_p, p_out = _run_cmd(["xdotool", "getwindowpid", wid], timeout=0.4)
                pid = p_out.strip() if ok_p else ""
                if pid == my_pid:
                    continue
                ok_c, c_out = _run_cmd(["xdotool", "getwindowclassname", wid], timeout=0.4)
                wm_class = c_out.strip() if ok_c else ""
                ok_n, n_out = _run_cmd(["xdotool", "getwindowname", wid], timeout=0.4)
                title = n_out.strip() if ok_n else ""
                if wm_class or title:
                    raw_entries.append((wid, wid_int, pid, wm_class, title))

    if not raw_entries:
        return []

    mru_order = _read_stacking_mru()
    mru_rank = {wid_int: idx for idx, wid_int in enumerate(mru_order)}
    raw_entries.sort(key=lambda item: mru_rank.get(item[1], len(mru_order) + 1))

    result: list[SwitcherWindow] = []
    for idx, (wid, wid_int, pid, wm_class, title) in enumerate(raw_entries):
        if len(result) >= _MAX_WINDOWS:
            break
        if idx < _MAX_TYPE_PROBES:
            keep, minimized = _probe_type_and_minimized(wid)
            if not keep:
                continue
        else:
            minimized = False

        matched_name, icon_pb = _ICON_RESOLVER.resolve(wm_class)
        app_label = _pretty_app_name(wm_class, title, matched_name)
        shown_title = title or app_label
        result.append(
            SwitcherWindow(
                wid=wid,
                wid_int=wid_int,
                title=shown_title,
                app_name=app_label,
                wm_class=wm_class,
                pid=pid,
                minimized=minimized,
                icon=icon_pb,
            )
        )
    return result


def activate_window(wid: str) -> bool:
    """Bring an X11 window (including minimized or other-workspace ones) to the front."""
    if _norm_wid(wid) is None:
        return False
    if shutil.which("wmctrl"):
        ok, _ = _run_cmd(["wmctrl", "-ia", wid])
        if ok:
            return True
    if shutil.which("xdotool"):
        ok, _ = _run_cmd(["xdotool", "windowactivate", wid])
        if ok:
            return True
    return False


def close_window(wid: str) -> bool:
    """Politely ask an X11 window to close."""
    if _norm_wid(wid) is None:
        return False
    if shutil.which("wmctrl"):
        ok, _ = _run_cmd(["wmctrl", "-ic", wid])
        if ok:
            return True
    if shutil.which("xdotool"):
        ok, _ = _run_cmd(["xdotool", "windowclose", wid])
        if ok:
            return True
    return False
