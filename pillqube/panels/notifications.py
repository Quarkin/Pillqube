"""Notifications panel: passive D-Bus listener, grouped cards, swipe-dismiss, mute, and DND."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
import html
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from pillqube.app import PopupKind, StripIndicator
from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import APP_NAME, CONFIG_DIR, CONFIG_FILE, PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Limits & timing
MAX_ITEMS = 100
MAX_ICON_CACHE = 32
MAX_ICON_BYTES = 2 * 1024 * 1024  # 2 MiB local icon file safety cap
MAX_PENDING_SERIALS = 128
ICON_PX = 28
BADGE_MOST = 9
CLEAR_CONFIRM_MS = 3000
DND_PENDING_MS = 2500
DISMISS_TOMBSTONE_MS = 10_000
AGE_REFRESH_S = 60
SWIPE_START_PX = 10.0
SWIPE_DISMISS_PX = 100.0
COMPACT_DND_ENTER_PX = 420
COMPACT_DND_EXIT_PX = 440

DANGER = Rgba(0xFF, 0x45, 0x3A, 0xFF)

_MARKUP_BREAK_RE = re.compile(r"</?(?:br|p)(?:\s[^>]*)?>", re.IGNORECASE)
_MARKUP_TAG_RE = re.compile(
    r"</?(?:b|i|u|a|img|span|font|em|strong)(?:\s[^>]*)?>", re.IGNORECASE
)
_SAFE_CLASS_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_UNIQUE_BUS_RE = re.compile(r"^:[0-9]+\.[0-9]+$")

_DND_GSETTINGS_CANDIDATES: tuple[tuple[str, str, bool], ...] = (
    # (schema, key, inverted) -> inverted=True means False == DND active
    ("org.cinnamon.desktop.notifications", "display-notifications", True),
    ("org.gnome.desktop.notifications", "show-banners", True),
)


def _now_unix_ms() -> int:
    return int(time.time() * 1000)


def _tick_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _relative_time(now_ms: int, at_ms: int) -> str:
    seconds = max(0, now_ms - at_ms) // 1000
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86_400}d"


def _strip_markup(raw: str) -> str:
    if not raw:
        return ""
    text = _MARKUP_BREAK_RE.sub(" ", raw)
    text = _MARKUP_TAG_RE.sub("", text)
    return html.unescape(text).strip()


def _first_line(raw: str) -> str:
    for line in raw.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return ""


# --- Pure domain types & logic ---


class Access(str, Enum):
    WAITING = "waiting"
    ALLOWED = "allowed"
    UNAVAILABLE = "unavailable"


@dataclass
class NotifItem:
    """Single notification entry held in memory for the current session."""

    id: int
    app: str
    title: str
    body: str
    at_ms: int
    app_icon: str = ""
    desktop_id: str = ""
    server_id: int = 0


def is_muted(app_name: str, muted_apps: list[str]) -> bool:
    """Return True when ``app_name`` matches an entry in ``muted_apps``."""
    needle = app_name.strip().lower()
    if not needle:
        return False
    return any(entry.strip().lower() == needle for entry in muted_apps if entry.strip())


def muted_with(existing: list[str], app_name: str) -> list[str]:
    """Append ``app_name`` to ``muted_apps`` if not already present."""
    out = list(existing)
    if app_name.strip() and not is_muted(app_name, out):
        out.append(app_name.strip())
    return out


def unmuted_without(existing: list[str], app_name: str) -> list[str]:
    """Remove ``app_name`` (case-insensitive) from ``muted_apps``."""
    needle = app_name.strip().lower()
    return [entry for entry in existing if entry.strip().lower() != needle]


def allow_popups(cfg_enabled: bool, suppressed: bool) -> bool:
    return cfg_enabled and not suppressed


def resolve_dnd_state(
    pending: Optional[tuple[bool, int]],
    os_dnd: bool,
    now_ms: int,
) -> tuple[bool, Optional[tuple[bool, int]]]:
    """Hold an optimistic DND toggle until OS state catches up or times out."""
    if pending is not None:
        target, started_ms = pending
        if os_dnd == target or (now_ms - started_ms) >= DND_PENDING_MS:
            return (os_dnd, None)
        return (target, pending)
    return (os_dnd, None)


def unread_after(unread: int, fresh: int, is_open: bool) -> int:
    return 0 if is_open else (unread + fresh)


def unread_badge(count: int) -> Optional[str]:
    if count <= 0:
        return None
    if count > BADGE_MOST:
        return f"{BADGE_MOST}+"
    return str(count)


class DismissTracker:
    """Suppresses recently dismissed notification IDs against stale snapshots."""

    def __init__(self, ttl_ms: int = DISMISS_TOMBSTONE_MS) -> None:
        self._ttl_ms = ttl_ms
        self._entries: dict[int, int] = {}

    def mark(self, item_id: int, now_ms: int) -> None:
        self._prune(now_ms)
        self._entries[item_id] = now_ms

    def mark_all(self, item_ids: list[int], now_ms: int) -> None:
        self._prune(now_ms)
        for item_id in item_ids:
            self._entries[item_id] = now_ms

    def is_suppressed(self, item_id: int, now_ms: int) -> bool:
        self._prune(now_ms)
        return item_id in self._entries

    def _prune(self, now_ms: int) -> None:
        expired = [k for k, ts in self._entries.items() if (now_ms - ts) >= self._ttl_ms]
        for k in expired:
            self._entries.pop(k, None)


class NotifStore:
    """Bounded in-memory notification list grouped by application."""

    def __init__(self, max_items: int = MAX_ITEMS) -> None:
        self._max_items = max(1, int(max_items))
        self.items: list[NotifItem] = []

    def upsert(self, item: NotifItem, replaces_id: int = 0) -> bool:
        """Insert or replace a notification; return True if an existing card was replaced."""
        target_idx: Optional[int] = None
        for idx, existing in enumerate(self.items):
            if existing.id == item.id:
                target_idx = idx
                break
            if (
                replaces_id > 0
                and existing.server_id == replaces_id
                and existing.app.lower() == item.app.lower()
            ):
                target_idx = idx
                break

        replaced = target_idx is not None
        if target_idx is not None:
            self.items.pop(target_idx)

        self.items.insert(0, item)
        if len(self.items) > self._max_items:
            self.items = self.items[: self._max_items]
        return replaced

    def get(self, item_id: int) -> Optional[NotifItem]:
        for item in self.items:
            if item.id == item_id:
                return item
        return None

    def set_server_id(self, item_id: int, server_id: int) -> None:
        if server_id <= 0:
            return
        for item in self.items:
            if item.id == item_id:
                item.server_id = server_id
                return

    def remove(self, item_id: int) -> Optional[NotifItem]:
        for idx, item in enumerate(self.items):
            if item.id == item_id:
                return self.items.pop(idx)
        return None

    def remove_by_server_id(self, server_id: int) -> Optional[NotifItem]:
        if server_id <= 0:
            return None
        for idx, item in enumerate(self.items):
            if item.server_id == server_id:
                return self.items.pop(idx)
        return None

    def clear(self) -> list[NotifItem]:
        removed = list(self.items)
        self.items.clear()
        return removed

    def grouped(self) -> list[tuple[str, list[NotifItem]]]:
        """Group items by app name, ordering newest groups and items first."""
        ordered = sorted(self.items, key=lambda i: (i.at_ms, i.id), reverse=True)
        groups: OrderedDict[str, tuple[str, list[NotifItem]]] = OrderedDict()
        for item in ordered:
            key = item.app.lower()
            if key not in groups:
                groups[key] = (item.app, [item])
            else:
                groups[key][1].append(item)
        return list(groups.values())


# --- Quote-aware TOML writer for [notifications] muted_apps ---


def _bracket_delta(raw_line: str) -> int:
    """Count net ``[`` minus ``]`` outside TOML quoted strings and comments."""
    quote: Optional[str] = None
    delta = 0
    i = 0
    n = len(raw_line)
    while i < n:
        ch = raw_line[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "#":
            break
        if ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            delta += 1
        elif ch == "]":
            delta -= 1
        i += 1
    return delta


def _split_comment(text: str) -> tuple[str, str]:
    """Split trailing ``# comment`` outside TOML quoted strings."""
    quote: Optional[str] = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return (text[:i], text[i:])
        i += 1
    return (text, "")


def _save_muted_apps_toml(muted_apps: list[str]) -> bool:
    """Update ``[notifications] muted_apps = [...]`` while preserving comments."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for muted_apps: %s", exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    array_toml = (
        "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in muted_apps) + "]"
    )
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(r"^\s*muted_apps\s*=")

    out: list[str] = []
    current_section = ""
    found_section = False
    replaced = False
    skip_brackets = 0

    for raw_line in lines:
        if skip_brackets > 0:
            skip_brackets += _bracket_delta(raw_line)
            if skip_brackets < 0:
                skip_brackets = 0
            continue

        ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else "")
        )
        line = raw_line[: len(raw_line) - len(ending)]

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == "notifications" and not replaced:
                out.append(f"muted_apps = {array_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "notifications":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "notifications" and not replaced and key_re.match(line):
            _, rhs = line.split("=", 1)
            code, comment = _split_comment(rhs)
            depth = _bracket_delta(code)
            if depth > 0:
                skip_brackets = depth
                out.append(f"muted_apps = {array_toml}{ending}")
            else:
                suffix = f" {comment}" if comment else ""
                out.append(f"muted_apps = {array_toml}{suffix}{ending}")
            replaced = True
            continue

        out.append(raw_line)

    if current_section == "notifications" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"muted_apps = {array_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[notifications]{newline}muted_apps = {array_toml}{newline}")

    updated = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid muted_apps config update: %s", exc)
        return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not write muted_apps config: %s", exc)
        return False


# --- Desktop DND integration (Cinnamon, GNOME, XFCE + local fallback) ---


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = 1.5) -> tuple[bool, str]:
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


@dataclass(frozen=True)
class _DndBackend:
    kind: str  # "gsettings" or "xfconf"
    target: str  # schema or channel
    key: str  # key or property
    inverted: bool


def _detect_dnd_backend() -> Optional[_DndBackend]:
    if shutil.which("gsettings"):
        for schema, key, inverted in _DND_GSETTINGS_CANDIDATES:
            ok, out = _run_cmd(["gsettings", "list-keys", schema])
            if ok and key in out.splitlines():
                return _DndBackend("gsettings", schema, key, inverted)
    if shutil.which("xfconf-query"):
        ok, _out = _run_cmd(["xfconf-query", "-c", "xfce4-notifyd", "-p", "/do-not-disturb"])
        if ok:
            return _DndBackend("xfconf", "xfce4-notifyd", "/do-not-disturb", False)
    return None


def _read_os_dnd(backend: Optional[_DndBackend]) -> Optional[bool]:
    if backend is None:
        return None
    if backend.kind == "gsettings":
        ok, out = _run_cmd(["gsettings", "get", backend.target, backend.key])
        if not ok:
            return None
        val_str = out.strip().lower()
        if val_str not in ("true", "false"):
            return None
        raw_bool = val_str == "true"
        return (not raw_bool) if backend.inverted else raw_bool
    if backend.kind == "xfconf":
        ok, out = _run_cmd(["xfconf-query", "-c", backend.target, "-p", backend.key])
        if not ok:
            return None
        val_str = out.strip().lower()
        if val_str not in ("true", "false"):
            return None
        return val_str == "true"
    return None


def _write_os_dnd(backend: Optional[_DndBackend], dnd_on: bool) -> bool:
    if backend is None:
        return False
    if backend.kind == "gsettings":
        write_val = (not dnd_on) if backend.inverted else dnd_on
        ok, _ = _run_cmd(
            ["gsettings", "set", backend.target, backend.key, "true" if write_val else "false"]
        )
        return ok
    if backend.kind == "xfconf":
        ok, _ = _run_cmd(
            [
                "xfconf-query",
                "-c",
                backend.target,
                "-p",
                backend.key,
                "-s",
                "true" if dnd_on else "false",
            ]
        )
        return ok
    return False


# --- App lookup & focusing helpers ---


def _build_app_lookup() -> tuple[dict[str, tuple[str, Optional[Gio.Icon]]], dict[str, str]]:
    """Index installed desktop apps by lowercase name / desktop stem for icon and launch lookup."""
    by_name: dict[str, tuple[str, Optional[Gio.Icon]]] = {}
    desktop_ids: dict[str, str] = {}
    try:
        all_apps = Gio.AppInfo.get_all()
    except Exception:  # noqa: BLE001
        return (by_name, desktop_ids)

    for info in all_apps:
        app_id = info.get_id() or ""
        name = (info.get_name() or "").strip().lower()
        gicon = info.get_icon()
        if name and name not in by_name:
            by_name[name] = (app_id, gicon)
        if app_id:
            stem = app_id[:-8].lower() if app_id.lower().endswith(".desktop") else app_id.lower()
            desktop_ids[stem] = app_id
            if stem not in by_name:
                by_name[stem] = (app_id, gicon)
    return (by_name, desktop_ids)


def _try_focus_x11_window(needle: str) -> bool:
    """Activate an already-open X11 window matching ``needle`` if ``xdotool`` is present."""
    if not shutil.which("xdotool"):
        return False
    cleaned = needle.strip()
    if not cleaned or not _SAFE_CLASS_RE.fullmatch(cleaned):
        return False
    ok, out = _run_cmd(
        ["xdotool", "search", "--onlyvisible", "--class", cleaned],
        timeout=0.8,
    )
    if not ok or not out.strip():
        return False
    my_pid = str(os.getpid())
    for raw_wid in out.splitlines():
        wid = raw_wid.strip()
        if not wid.isdigit():
            continue
        ok_pid, pid_out = _run_cmd(["xdotool", "getwindowpid", wid], timeout=0.6)
        if ok_pid and pid_out.strip() == my_pid:
            continue
        ok_act, _ = _run_cmd(["xdotool", "windowactivate", wid], timeout=0.8)
        if ok_act:
            return True
    return False


def _open_notification_app(app_name: str, desktop_id: str) -> None:
    """Focus the running app window if found, otherwise launch its desktop entry."""
    candidates: list[str] = []
    if desktop_id:
        stem = desktop_id[:-8] if desktop_id.lower().endswith(".desktop") else desktop_id
        candidates.append(stem)
        if "." in stem:
            candidates.append(stem.rsplit(".", 1)[-1])
    if app_name:
        candidates.append(app_name)

    for cand in candidates:
        if _try_focus_x11_window(cand):
            return

    if desktop_id:
        try:
            info = Gio.DesktopAppInfo.new(desktop_id)
            if info is not None:
                info.launch([], None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not launch %s: %s", desktop_id, exc)


def _close_server_notifications(server_ids: list[int]) -> None:
    """Best-effort CloseNotification calls over the normal session bus."""
    valid = [int(sid) for sid in server_ids if sid > 0]
    if not valid:
        return
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
            | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications",
            None,
        )
    except GLib.Error:
        return
    for sid in valid:
        try:
            proxy.call_sync(
                "CloseNotification",
                GLib.Variant("(u)", (sid,)),
                Gio.DBusCallFlags.NONE,
                800,
                None,
            )
        except GLib.Error:
            continue


def _local_icon_path(raw: str) -> Optional[Path]:
    if not raw:
        return None
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        if parsed.netloc not in ("", "localhost"):
            return None
        path_str = url2pathname(parsed.path)
    elif raw.startswith("/"):
        path_str = raw
    else:
        return None
    if "\x00" in path_str:
        return None
    path = Path(path_str)
    try:
        st = path.stat()
        if path.is_file() and 0 < st.st_size <= MAX_ICON_BYTES:
            return path
    except OSError:
        return None
    return None


# --- Passive D-Bus monitor ---


class _NotifMonitor:
    """Passive BecomeMonitor connection reading org.freedesktop.Notifications traffic."""

    def __init__(
        self,
        on_notify: Any,
        on_reply: Any,
        on_closed: Any,
        on_status: Any,
    ) -> None:
        self._on_notify = on_notify
        self._on_reply = on_reply
        self._on_closed = on_closed
        self._on_status = on_status
        self._conn: Optional[Gio.DBusConnection] = None
        self._filter_id: int = 0
        self._server_owner: str = ""
        self._serial_lock = threading.Lock()
        self._pending_serials: OrderedDict[int, int] = OrderedDict()
        self._next_seq = 1
        self._stopped = False
        self._thread = threading.Thread(
            target=self._start,
            name="pillqube-notif-monitor",
            daemon=True,
        )
        self._thread.start()

    def _lookup_server_owner(self) -> str:
        """Resolve the notification daemon's unique bus name for scoped return matching."""
        try:
            session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            res = session.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetNameOwner",
                GLib.Variant("(s)", ("org.freedesktop.Notifications",)),
                GLib.VariantType.new("(s)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            owner = res.get_child_value(0).get_string()
            if _UNIQUE_BUS_RE.fullmatch(owner):
                return owner
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _start(self) -> None:
        try:
            self._server_owner = self._lookup_server_owner()
            address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            if not address:
                raise RuntimeError("No session bus address")
            conn = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CLIENT,
                None,
                None,
            )
            conn.set_exit_on_close(False)

            rules = [
                "type='method_call',interface='org.freedesktop.Notifications',member='Notify'",
                "type='signal',interface='org.freedesktop.Notifications',member='NotificationClosed'",
            ]
            if self._server_owner:
                rules.append(f"type='method_return',sender='{self._server_owner}'")

            conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus.Monitoring",
                "BecomeMonitor",
                GLib.Variant("(asu)", (rules, 0)),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            if self._stopped:
                conn.close(None, None, None)
                return

            self._conn = conn
            try:
                self._filter_id = conn.add_filter(self._on_dbus_message, None)
            except TypeError:
                self._filter_id = conn.add_filter(self._on_dbus_message)

            GLib.idle_add(self._on_status, Access.ALLOWED)
        except Exception as exc:  # noqa: BLE001
            logger.debug("notification monitor unavailable: %s", exc)
            if not self._stopped:
                GLib.idle_add(self._on_status, Access.UNAVAILABLE)

    def _on_dbus_message(
        self,
        _conn: Gio.DBusConnection,
        message: Gio.DBusMessage,
        incoming: bool,
        *_extra: Any,
    ) -> Optional[Gio.DBusMessage]:
        if self._stopped or not incoming:
            return None

        try:
            msg_type = message.get_message_type()
            body_var = message.get_body()
            if body_var is None:
                return None

            if (
                msg_type == Gio.DBusMessageType.METHOD_RETURN
                and self._server_owner
                and message.get_sender() == self._server_owner
                and body_var.get_type_string() == "(u)"
            ):
                reply_serial = int(message.get_reply_serial())
                with self._serial_lock:
                    seq = self._pending_serials.pop(reply_serial, None)
                if seq is not None:
                    server_id = int(body_var.get_child_value(0).get_uint32())
                    if server_id > 0:
                        GLib.idle_add(self._on_reply, (seq, server_id))
                return None

            iface = message.get_interface()
            member = message.get_member()
            if iface != "org.freedesktop.Notifications":
                return None

            if msg_type == Gio.DBusMessageType.METHOD_CALL and member == "Notify":
                if body_var.get_type_string() != "(susssasa{sv}i)":
                    return None
                app_name = body_var.get_child_value(0).get_string()
                replaces_id = int(body_var.get_child_value(1).get_uint32())
                app_icon = body_var.get_child_value(2).get_string()
                summary = body_var.get_child_value(3).get_string()
                body = body_var.get_child_value(4).get_string()
                hints_var = body_var.get_child_value(6)

                if app_name.strip().lower() == APP_NAME.lower():
                    return None
                is_sync = (
                    hints_var.lookup_value("x-canonical-private-synchronous", None) is not None
                    or hints_var.lookup_value("synchronous", None) is not None
                )
                t_var = hints_var.lookup_value("transient", None)
                is_transient = (
                    t_var is not None
                    and t_var.get_type_string() == "b"
                    and t_var.get_boolean()
                )
                if is_sync and is_transient:
                    return None

                d_var = hints_var.lookup_value("desktop-entry", GLib.VariantType.new("s"))
                desktop_entry = d_var.get_string().strip() if d_var is not None else ""

                serial = int(message.get_serial())
                with self._serial_lock:
                    seq = self._next_seq
                    self._next_seq += 1
                    if self._server_owner and serial > 0:
                        self._pending_serials[serial] = seq
                        while len(self._pending_serials) > MAX_PENDING_SERIALS:
                            self._pending_serials.popitem(last=False)

                clean_summary = " ".join(_strip_markup(summary).split())
                payload = (
                    seq,
                    app_name.strip(),
                    replaces_id,
                    app_icon.strip(),
                    clean_summary,
                    _strip_markup(body),
                    desktop_entry,
                    _now_unix_ms(),
                )
                GLib.idle_add(self._on_notify, payload)

            elif msg_type == Gio.DBusMessageType.SIGNAL and member == "NotificationClosed":
                if body_var.get_type_string() != "(uu)":
                    return None
                server_id = int(body_var.get_child_value(0).get_uint32())
                reason = int(body_var.get_child_value(1).get_uint32())
                if reason == 2 and server_id > 0:  # 2 == dismissed by user
                    GLib.idle_add(self._on_closed, server_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("notification message parse skipped: %s", exc)
        return None

    def stop(self) -> None:
        self._stopped = True
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                if self._filter_id:
                    conn.remove_filter(self._filter_id)
                    self._filter_id = 0
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.close(None, None, None)
            except Exception:  # noqa: BLE001
                pass


# --- Notifications Panel ---


class NotifPanel(BasePanel):
    """GTK 3 Notifications tab with grouped history, DND toggle, mute, and swipe-dismiss."""

    panel_id = PanelId.NOTIFICATIONS

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._store = NotifStore(MAX_ITEMS)
        self._dismissed = DismissTracker()
        self._next_id = 1
        self._seq_to_id: OrderedDict[int, int] = OrderedDict()
        self._access = Access.WAITING
        self._unread = 0
        self._clear_armed_ms: Optional[int] = None
        self._clear_timer: Optional[int] = None
        self._age_timer: Optional[int] = None
        self._stopped = False

        # DND state (OS-backed when available, local fallback otherwise)
        self._dnd_backend: Optional[_DndBackend] = None
        self._dnd_backend_checked = False
        self._dnd = False
        self._dnd_pending: Optional[tuple[bool, int]] = None

        # Config mirror & serialized muted_apps writes
        self._enabled = True
        self._muted_apps: list[str] = []
        self._muted_save_lock = threading.Lock()
        self._without_banners = False
        self._popups_enabled = True
        self._sync_cfg()

        # Lazy desktop app & icon caches
        self._app_by_name: Optional[dict[str, tuple[str, Optional[Gio.Icon]]]] = None
        self._desktop_ids: Optional[dict[str, str]] = None
        self._pixbuf_cache: OrderedDict[str, GdkPixbuf.Pixbuf] = OrderedDict()

        # Swipe gesture tracking
        self._swipe_item_id: Optional[int] = None
        self._swipe_card: Optional[Gtk.Widget] = None
        self._swipe_start_x = 0.0
        self._swipe_start_y = 0.0
        self._swipe_active = False
        self._swipe_cancelled = False
        self._compact_dnd = False

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._list_sig: Optional[tuple[Any, ...]] = None
        self._clear_armed_shown: Optional[bool] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached = False

        self._monitor = _NotifMonitor(
            on_notify=self._on_dbus_notify,
            on_reply=self._on_dbus_reply,
            on_closed=self._on_dbus_closed,
            on_status=self._on_monitor_status,
        )
        run_background(self._init_dnd_backend, self._on_dnd_backend_ready)

    def _sync_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        self._enabled = bool(cfg.notifications.enabled)
        self._muted_apps = list(cfg.notifications.muted_apps)
        self._without_banners = bool(cfg.notifications.without_banners)
        self._popups_enabled = bool(cfg.popups.notifications)

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _emit_updated(self) -> None:
        emit = getattr(self.app, "emit_event", None)
        if callable(emit):
            emit("notifications_updated", None)

    # --- DND background sync ---

    @staticmethod
    def _init_dnd_backend() -> tuple[Optional[_DndBackend], Optional[bool]]:
        backend = _detect_dnd_backend()
        current = _read_os_dnd(backend)
        return (backend, current)

    def _on_dnd_backend_ready(self, result: Any, err: Optional[Exception]) -> None:
        if self._stopped or err is not None or not isinstance(result, tuple):
            return
        backend, current = result
        self._dnd_backend = backend
        self._dnd_backend_checked = True
        if current is not None:
            self._dnd, self._dnd_pending = resolve_dnd_state(
                self._dnd_pending, current, _tick_ms()
            )
            self._sync_header()

    def _refresh_dnd_async(self) -> None:
        if not self._dnd_backend_checked or self._dnd_backend is None:
            return
        backend = self._dnd_backend

        def _done(os_dnd: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or not isinstance(os_dnd, bool):
                return
            self._dnd, self._dnd_pending = resolve_dnd_state(
                self._dnd_pending, os_dnd, _tick_ms()
            )
            self._sync_header()

        run_background(lambda: _read_os_dnd(backend), _done)

    # --- D-Bus callbacks (UI thread via GLib.idle_add) ---

    def _on_monitor_status(self, status: Access) -> bool:
        if self._stopped:
            return False
        self._access = status
        if self._widget is not None:
            self._refresh_ui()
        return False

    def _on_dbus_reply(self, payload: tuple[int, int]) -> bool:
        if self._stopped:
            return False
        seq, server_id = payload
        item_id = self._seq_to_id.pop(seq, None)
        if item_id is not None and server_id > 0:
            self._store.set_server_id(item_id, server_id)
        return False

    def _on_dbus_notify(
        self,
        payload: tuple[int, str, int, str, str, str, str, int],
    ) -> bool:
        if self._stopped or not self._enabled:
            return False
        seq, app_raw, replaces_id, app_icon, summary, body, desktop_entry, at_ms = payload
        self._access = Access.ALLOWED

        if not app_raw and desktop_entry:
            app_name = desktop_entry.replace("-", " ").replace(".", " ").title()
        else:
            app_name = app_raw or "App"
        title = summary or app_name

        desktop_id = self._resolve_desktop_id(app_name, desktop_entry)
        item_id = self._next_id
        self._next_id += 1
        item = NotifItem(
            id=item_id,
            app=app_name,
            title=title,
            body=body,
            at_ms=at_ms,
            app_icon=app_icon,
            desktop_id=desktop_id,
            server_id=replaces_id if replaces_id > 0 else 0,
        )

        replaced = self._store.upsert(item, replaces_id=replaces_id)
        self._seq_to_id[seq] = item_id
        while len(self._seq_to_id) > MAX_PENDING_SERIALS:
            self._seq_to_id.popitem(last=False)

        muted = is_muted(item.app, self._muted_apps)
        if not muted:
            if not replaced:
                self._unread = unread_after(self._unread, 1, self._is_open)
            suppressed = self._dnd or self._without_banners
            if allow_popups(self._popups_enabled, suppressed):
                push = getattr(self.app, "push_popup", None)
                if callable(push):
                    push(
                        PopupKind.notification(
                            app=item.app,
                            title=item.title,
                            body=_first_line(item.body),
                            app_id=item.desktop_id or item.app,
                        )
                    )

        self._refresh_dnd_async()
        if self._is_open and self._widget is not None:
            self._list_sig = None
            self._refresh_ui()
        else:
            self._emit_updated()
        return False

    def _on_dbus_closed(self, server_id: int) -> bool:
        if self._stopped:
            return False
        removed = self._store.remove_by_server_id(server_id)
        if removed is not None:
            self._dismissed.mark(removed.id, _tick_ms())
            if not self._is_open and self._unread > 0:
                self._unread = min(self._unread, len(self._store.items))
                self._emit_updated()
            elif self._is_open and self._widget is not None:
                self._list_sig = None
                self._refresh_ui()
        return False

    # --- App/icon lookup ---

    def _ensure_app_cache(self) -> None:
        if self._app_by_name is None or self._desktop_ids is None:
            self._app_by_name, self._desktop_ids = _build_app_lookup()

    def _resolve_desktop_id(self, app_name: str, desktop_entry: str) -> str:
        self._ensure_app_cache()
        assert self._app_by_name is not None and self._desktop_ids is not None
        if desktop_entry:
            cand = desktop_entry.lower()
            if cand.endswith(".desktop"):
                cand = cand[:-8]
            if cand in self._desktop_ids:
                return self._desktop_ids[cand]
            direct = (
                f"{desktop_entry}.desktop"
                if not desktop_entry.endswith(".desktop")
                else desktop_entry
            )
            try:
                if Gio.DesktopAppInfo.new(direct) is not None:
                    return direct
            except (TypeError, GLib.Error):
                pass
        match = self._app_by_name.get(app_name.strip().lower())
        return match[0] if match is not None else ""

    def _make_item_icon(self, item: NotifItem) -> Gtk.Image:
        # 1. Local image path from app_icon
        local_path = _local_icon_path(item.app_icon)
        if local_path is not None:
            key = str(local_path)
            pb = self._pixbuf_cache.get(key)
            if pb is None:
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(key, ICON_PX, ICON_PX, True)
                    self._pixbuf_cache[key] = pb
                    while len(self._pixbuf_cache) > MAX_ICON_CACHE:
                        self._pixbuf_cache.popitem(last=False)
                except GLib.Error:
                    pb = None
            else:
                self._pixbuf_cache.move_to_end(key)
            if pb is not None:
                return Gtk.Image.new_from_pixbuf(pb)

        # 2. Named icon in active icon theme
        if item.app_icon and "/" not in item.app_icon:
            icon_theme = Gtk.IconTheme.get_default()
            if icon_theme is not None and icon_theme.has_icon(item.app_icon):
                img = Gtk.Image.new_from_icon_name(item.app_icon, Gtk.IconSize.DND)
                img.set_pixel_size(ICON_PX)
                return img

        # 3. Desktop entry / installed app icon
        self._ensure_app_cache()
        assert self._app_by_name is not None
        gicon: Optional[Gio.Icon] = None
        if item.desktop_id:
            try:
                info = Gio.DesktopAppInfo.new(item.desktop_id)
                if info is not None:
                    gicon = info.get_icon()
            except (TypeError, GLib.Error):
                pass
        if gicon is None:
            match = self._app_by_name.get(item.app.strip().lower())
            if match is not None:
                gicon = match[1]
        if gicon is not None:
            img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.DND)
            img.set_pixel_size(ICON_PX)
            return img

        # 4. Fallback symbolic icon
        img = Gtk.Image.new_from_icon_name(
            "preferences-system-notifications-symbolic", Gtk.IconSize.DND
        )
        img.set_pixel_size(20)
        return img

    # --- CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        pill_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        pill_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x22)
        dnd_on_bg = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x33)
        danger_bg = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x33)
        card_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        card_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1B)

        css = f"""
        .pq-notif-title {{
            color: {theme.text.to_css()};
            font-size: 13px;
            font-weight: 700;
        }}
        .pq-notif-count {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        .pq-notif-pill {{
            background-image: none;
            background-color: {pill_bg.to_css()};
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 12px;
            padding: 2px 10px;
            font-size: 11px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-notif-pill:hover {{
            background-color: {pill_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-notif-dnd-on {{
            background-color: {dnd_on_bg.to_css()};
            color: {theme.accent.to_css()};
        }}
        .pq-notif-clear-armed {{
            background-image: none;
            background-color: {danger_bg.to_css()};
            color: {DANGER.to_css()};
            border: none;
            border-radius: 12px;
            padding: 2px 10px;
            font-size: 11px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-notif-group {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-weight: 600;
        }}
        .pq-notif-card {{
            background-color: {card_bg.to_css()};
            border-radius: 12px;
            padding: 8px 10px;
        }}
        .pq-notif-card:hover {{
            background-color: {card_hover.to_css()};
        }}
        .pq-notif-item-title {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 700;
        }}
        .pq-notif-item-body {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-notif-age {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
        }}
        .pq-notif-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-notif-icon-btn:hover {{
            background-color: {pill_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-notif-muted-btn {{
            color: {theme.accent.to_css()};
        }}
        .pq-notif-empty-title {{
            color: {theme.text.to_css()};
            font-size: 14px;
            font-weight: 700;
        }}
        .pq-notif-empty-sub {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("notifications CSS update failed: %s", exc)

    # --- UI construction ---

    def build(self) -> Gtk.Widget:
        screen = Gdk.Screen.get_default()
        if screen is not None and not self._css_attached:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                self._css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
            )
            self._css_attached = True

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        # Header row: title + count on left; DND + Clear all on right
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        head.connect("size-allocate", self._on_head_size_allocate)

        title_lbl = Gtk.Label(label="Notifications")
        title_lbl.get_style_context().add_class("pq-notif-title")
        self._count_lbl = Gtk.Label(label="0")
        self._count_lbl.get_style_context().add_class("pq-notif-count")

        self._clear_btn = Gtk.Button()
        self._clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.set_no_show_all(True)
        self._clear_btn.connect("clicked", self._on_clear_all_clicked)

        self._dnd_btn = Gtk.Button()
        self._dnd_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._dnd_btn.set_focus_on_click(False)
        self._dnd_btn.get_style_context().add_class("pq-notif-pill")
        self._dnd_btn.set_tooltip_text("Do not disturb")
        dnd_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._dnd_icon = Gtk.Image.new_from_icon_name(
            "weather-clear-night-symbolic", Gtk.IconSize.MENU
        )
        self._dnd_icon.set_pixel_size(12)
        self._dnd_lbl = Gtk.Label(label="Do not disturb")
        self._dnd_lbl.set_no_show_all(True)
        self._dnd_lbl.show()
        dnd_inner.pack_start(self._dnd_icon, False, False, 0)
        dnd_inner.pack_start(self._dnd_lbl, False, False, 0)
        self._dnd_btn.add(dnd_inner)
        self._dnd_btn.connect("clicked", self._on_toggle_dnd)

        head.pack_start(title_lbl, False, False, 0)
        head.pack_start(self._count_lbl, False, False, 2)
        head.pack_end(self._clear_btn, False, False, 0)
        head.pack_end(self._dnd_btn, False, False, 0)

        # Body stack: message page vs scrollable grouped list
        self._body_stack = Gtk.Stack()
        self._body_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._body_stack.set_vexpand(True)

        msg_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        msg_box.set_valign(Gtk.Align.CENTER)
        msg_box.set_halign(Gtk.Align.CENTER)
        msg_icon = Gtk.Image.new_from_icon_name(
            "preferences-system-notifications-symbolic", Gtk.IconSize.DIALOG
        )
        msg_icon.set_pixel_size(28)
        self._msg_title = Gtk.Label()
        self._msg_title.get_style_context().add_class("pq-notif-empty-title")
        self._msg_sub = Gtk.Label()
        self._msg_sub.get_style_context().add_class("pq-notif-empty-sub")
        self._msg_sub.set_line_wrap(True)
        self._msg_sub.set_justify(Gtk.Justification.CENTER)
        msg_box.pack_start(msg_icon, False, False, 2)
        msg_box.pack_start(self._msg_title, False, False, 0)
        msg_box.pack_start(self._msg_sub, False, False, 0)
        self._body_stack.add_named(msg_box, "message")

        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._list_scroll = Gtk.ScrolledWindow()
        self._list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_scroll.set_overlay_scrolling(True)
        self._list_scroll.add(self._list_box)
        self._body_stack.add_named(self._list_scroll, "list")

        root.pack_start(head, False, False, 0)
        root.pack_start(self._body_stack, True, True, 0)

        self._apply_css()
        root.show_all()
        self._sync_header()
        self._refresh_ui()
        return root

    # --- Panel lifecycle ---

    def _start_age_timer(self) -> None:
        if self._age_timer is None and self._is_open and not self._stopped:
            self._age_timer = GLib.timeout_add_seconds(AGE_REFRESH_S, self._on_age_tick)

    def _stop_age_timer(self) -> None:
        if self._age_timer is not None:
            GLib.source_remove(self._age_timer)
            self._age_timer = None

    def _on_age_tick(self) -> bool:
        if self._stopped or not self._is_open:
            self._age_timer = None
            return False
        if self._widget is not None and self._store.items:
            self._refresh_ui()
        return True

    def on_open(self) -> None:
        super().on_open()
        self._sync_cfg()
        had_unread = self._unread > 0
        self._unread = 0
        self._theme_sig = None
        self._list_sig = None
        self._apply_css()
        self._refresh_dnd_async()
        self._refresh_ui()
        self._start_age_timer()
        if had_unread:
            self._emit_updated()

    def on_close(self) -> None:
        super().on_close()
        self._stop_age_timer()
        self._cancel_clear_arm()
        self._reset_swipe()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_cfg()
            self._theme_sig = None
            self._apply_css()
            if self._is_open and self._widget is not None:
                self._list_sig = None
                self._refresh_ui()

    def strip_indicator(self) -> Optional[StripIndicator]:
        badge = unread_badge(self._unread)
        if badge is None:
            return None
        return StripIndicator(
            icon_name="preferences-system-notifications-symbolic",
            badge=badge,
            color=DANGER,
        )

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_age_timer()
        self._cancel_clear_arm()
        self._reset_swipe()
        self._monitor.stop()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- UI refresh ---

    def _on_head_size_allocate(self, _widget: Gtk.Widget, alloc: Gdk.Rectangle) -> None:
        if not self._compact_dnd and alloc.width < COMPACT_DND_ENTER_PX:
            self._compact_dnd = True
            self._dnd_lbl.set_visible(False)
        elif self._compact_dnd and alloc.width > COMPACT_DND_EXIT_PX:
            self._compact_dnd = False
            self._dnd_lbl.set_visible(True)

    def _sync_header(self) -> None:
        if self._widget is None:
            return
        count = len(self._store.items)
        self._count_lbl.set_text(str(count))

        dnd_ctx = self._dnd_btn.get_style_context()
        if self._dnd:
            dnd_ctx.add_class("pq-notif-dnd-on")
        else:
            dnd_ctx.remove_class("pq-notif-dnd-on")
        if self._dnd_backend is None:
            self._dnd_btn.set_tooltip_text(
                "Mute Pillqube notification popups"
                if not self._dnd
                else "Unmute Pillqube notification popups"
            )
        else:
            self._dnd_btn.set_tooltip_text("Do not disturb")

        if count <= 0:
            self._clear_btn.hide()
            return

        armed = self._clear_armed_ms is not None and (
            (_tick_ms() - self._clear_armed_ms) <= CLEAR_CONFIRM_MS
        )
        if armed != self._clear_armed_shown:
            self._clear_armed_shown = armed
            c_ctx = self._clear_btn.get_style_context()
            if armed:
                c_ctx.remove_class("pq-notif-pill")
                c_ctx.add_class("pq-notif-clear-armed")
                self._clear_btn.set_label("Clear all?")
            else:
                c_ctx.remove_class("pq-notif-clear-armed")
                c_ctx.add_class("pq-notif-pill")
                self._clear_btn.set_label("Clear all")
        self._clear_btn.show()

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        self._sync_header()

        if not self._enabled:
            self._msg_title.set_text("Notifications are off")
            self._msg_sub.set_text("Enable [notifications] in config.toml to track them here")
            self._body_stack.set_visible_child_name("message")
            return

        if self._access is Access.UNAVAILABLE:
            self._msg_title.set_text("Notification monitoring unavailable")
            self._msg_sub.set_text("Your session D-Bus policy did not allow passive monitoring")
            self._body_stack.set_visible_child_name("message")
            return

        groups = self._store.grouped()
        if not groups:
            self._list_sig = ()
            _clear_children(self._list_box)
            self._msg_title.set_text("You're all caught up")
            self._msg_sub.set_text("New notifications from your apps show up here")
            self._body_stack.set_visible_child_name("message")
            return

        self._body_stack.set_visible_child_name("list")
        now_ms = _now_unix_ms()
        sig = tuple(
            (
                app,
                is_muted(app, self._muted_apps),
                tuple(
                    (
                        it.id,
                        it.title,
                        _first_line(it.body),
                        it.app_icon,
                        _relative_time(now_ms, it.at_ms),
                    )
                    for it in items
                ),
            )
            for app, items in groups
        )
        if sig == self._list_sig:
            return
        self._list_sig = sig

        self._reset_swipe()
        _clear_children(self._list_box)

        for app, items in groups:
            muted = is_muted(app, self._muted_apps)
            grp_text = f"{app} · Muted" if muted else app
            grp_lbl = Gtk.Label(label=grp_text)
            grp_lbl.get_style_context().add_class("pq-notif-group")
            grp_lbl.set_xalign(0.0)
            grp_lbl.set_margin_start(4)
            grp_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            self._list_box.pack_start(grp_lbl, False, False, 0)
            for item in items:
                self._list_box.pack_start(self._build_card(item, now_ms, muted), False, False, 0)

        self._list_box.show_all()

    def _build_card(self, item: NotifItem, now_ms: int, muted: bool) -> Gtk.Widget:
        overlay = Gtk.Overlay()

        card_evt = Gtk.EventBox()
        card_evt.set_visible_window(True)
        card_evt.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        card_evt.get_style_context().add_class("pq-notif-card")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon_img = self._make_item_icon(item)
        icon_img.set_valign(Gtk.Align.CENTER)

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_valign(Gtk.Align.CENTER)
        col.set_hexpand(True)

        top_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        # Keep right margin clear so title text never sits underneath the top-right icons.
        top_line.set_margin_end(54)
        t_lbl = Gtk.Label(label=item.title)
        t_lbl.get_style_context().add_class("pq-notif-item-title")
        t_lbl.set_xalign(0.0)
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        age_lbl = Gtk.Label(label=_relative_time(now_ms, item.at_ms))
        age_lbl.get_style_context().add_class("pq-notif-age")
        age_lbl.set_xalign(1.0)
        top_line.pack_start(t_lbl, True, True, 0)
        top_line.pack_end(age_lbl, False, False, 0)

        body_line = _first_line(item.body)
        col.pack_start(top_line, False, False, 0)
        if body_line:
            b_lbl = Gtk.Label(label=body_line)
            b_lbl.get_style_context().add_class("pq-notif-item-body")
            b_lbl.set_xalign(0.0)
            b_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            col.pack_start(b_lbl, False, False, 0)

        row.pack_start(icon_img, False, False, 0)
        row.pack_start(col, True, True, 0)
        card_evt.add(row)

        card_evt.connect("button-press-event", self._on_card_press, item.id, overlay)
        card_evt.connect("motion-notify-event", self._on_card_motion, item.id, overlay)
        card_evt.connect("button-release-event", self._on_card_release, item.id, overlay)
        card_evt.connect("grab-broken-event", self._on_card_grab_broken, item.id)
        overlay.add(card_evt)

        # Top-right overlay controls (Mute/Unmute + Dismiss) never trigger card open or swipe.
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        actions.set_halign(Gtk.Align.END)
        actions.set_valign(Gtk.Align.START)
        actions.set_margin_top(6)
        actions.set_margin_end(6)

        mute_btn = Gtk.Button()
        mute_btn.set_relief(Gtk.ReliefStyle.NONE)
        mute_btn.set_focus_on_click(False)
        m_ctx = mute_btn.get_style_context()
        m_ctx.add_class("pq-notif-icon-btn")
        if muted:
            m_ctx.add_class("pq-notif-muted-btn")
            mute_btn.set_tooltip_text(f"Unmute notifications from {item.app}")
            mute_icon_name = "notifications-disabled-symbolic"
        else:
            mute_btn.set_tooltip_text(f"Mute notifications from {item.app}")
            mute_icon_name = "audio-volume-muted-symbolic"
        mute_img = Gtk.Image.new_from_icon_name(mute_icon_name, Gtk.IconSize.MENU)
        mute_img.set_pixel_size(12)
        mute_btn.set_image(mute_img)
        mute_btn.connect("clicked", self._on_mute_clicked, item.app)

        dismiss_btn = Gtk.Button()
        dismiss_btn.set_relief(Gtk.ReliefStyle.NONE)
        dismiss_btn.set_focus_on_click(False)
        dismiss_btn.get_style_context().add_class("pq-notif-icon-btn")
        dismiss_btn.set_tooltip_text("Dismiss")
        d_img = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        d_img.set_pixel_size(12)
        dismiss_btn.set_image(d_img)
        dismiss_btn.connect("clicked", self._on_dismiss_clicked, item.id)

        actions.pack_start(mute_btn, False, False, 0)
        actions.pack_start(dismiss_btn, False, False, 0)
        overlay.add_overlay(actions)
        return overlay

    # --- Header & card action handlers ---

    def _cancel_clear_arm(self) -> None:
        self._clear_armed_ms = None
        if self._clear_timer is not None:
            GLib.source_remove(self._clear_timer)
            self._clear_timer = None

    def _on_clear_arm_expired(self) -> bool:
        self._clear_timer = None
        self._clear_armed_ms = None
        self._sync_header()
        return False

    def _on_clear_all_clicked(self, _button: Gtk.Button) -> None:
        if not self._store.items:
            return
        now = _tick_ms()
        if self._clear_armed_ms is None or (now - self._clear_armed_ms) > CLEAR_CONFIRM_MS:
            self._cancel_clear_arm()
            self._clear_armed_ms = now
            self._clear_timer = GLib.timeout_add(
                CLEAR_CONFIRM_MS + 50, self._on_clear_arm_expired
            )
            self._sync_header()
            return

        self._cancel_clear_arm()
        removed_items = self._store.clear()
        self._dismissed.mark_all([it.id for it in removed_items], now)
        server_ids = [it.server_id for it in removed_items if it.server_id > 0]
        if server_ids:
            run_background(lambda sids=server_ids: _close_server_notifications(sids))
        self._unread = 0
        self._list_sig = None
        self._emit_updated()
        self._refresh_ui()

    def _on_toggle_dnd(self, _button: Gtk.Button) -> None:
        target = not self._dnd
        self._dnd = target
        backend = self._dnd_backend
        if backend is None:
            self._dnd_pending = None
            self._sync_header()
            return

        self._dnd_pending = (target, _tick_ms())
        self._sync_header()

        def _done(ok: Any, err: Optional[Exception]) -> None:
            if self._stopped:
                return
            if err is not None or not ok:
                self._dnd_pending = None
                self._refresh_dnd_async()
                return
            self._refresh_dnd_async()

        run_background(lambda b=backend, v=target: _write_os_dnd(b, v), _done)

    def _on_dismiss_clicked(self, _button: Gtk.Button, item_id: int) -> None:
        self._dismiss_item(item_id)

    def _dismiss_item(self, item_id: int) -> None:
        removed = self._store.remove(item_id)
        if removed is None:
            return
        self._dismissed.mark(removed.id, _tick_ms())
        if removed.server_id > 0:
            sid = removed.server_id
            run_background(lambda s=sid: _close_server_notifications([s]))
        self._unread = min(self._unread, len(self._store.items))
        self._list_sig = None
        self._emit_updated()
        self._refresh_ui()

    def _on_mute_clicked(self, _button: Gtk.Button, app_name: str) -> None:
        if not app_name.strip():
            return
        if is_muted(app_name, self._muted_apps):
            updated = unmuted_without(self._muted_apps, app_name)
        else:
            updated = muted_with(self._muted_apps, app_name)
        self._muted_apps = updated
        self._list_sig = None
        self._refresh_ui()

        snapshot = list(updated)

        def _persist() -> bool:
            with self._muted_save_lock:
                return _save_muted_apps_toml(snapshot)

        def _done(ok: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or not ok:
                return
            reload_fn = getattr(self.app, "reload_config", None)
            if callable(reload_fn):
                reload_fn()

        run_background(_persist, _done)

    def _open_item(self, item: NotifItem) -> None:
        app_name = item.app
        desktop_id = item.desktop_id
        collapse = getattr(self.app, "collapse", None)
        if callable(collapse):
            collapse()
        run_background(lambda a=app_name, d=desktop_id: _open_notification_app(a, d))

    # --- Swipe-to-dismiss & card click handling ---

    def _reset_swipe(self) -> None:
        card = self._swipe_card
        if card is not None:
            card.set_margin_start(0)
            card.set_margin_end(0)
            card.set_opacity(1.0)
        self._swipe_card = None
        self._swipe_item_id = None
        self._swipe_active = False
        self._swipe_cancelled = False

    def _on_card_press(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventButton,
        item_id: int,
        card_widget: Gtk.Widget,
    ) -> bool:
        if event.button != 1:
            return False
        self._reset_swipe()
        self._swipe_item_id = item_id
        self._swipe_card = card_widget
        self._swipe_start_x = float(event.x_root)
        self._swipe_start_y = float(event.y_root)
        return True

    def _on_card_motion(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventMotion,
        item_id: int,
        card_widget: Gtk.Widget,
    ) -> bool:
        if self._swipe_item_id != item_id or self._swipe_cancelled:
            return False
        dx = float(event.x_root) - self._swipe_start_x
        dy = float(event.y_root) - self._swipe_start_y
        if not self._swipe_active:
            if abs(dy) >= SWIPE_START_PX and abs(dy) > abs(dx):
                self._swipe_cancelled = True
                return False
            if abs(dx) >= SWIPE_START_PX and abs(dx) > abs(dy):
                self._swipe_active = True
            else:
                return False

        card_widget.set_margin_start(max(0, int(round(dx))))
        card_widget.set_margin_end(max(0, int(round(-dx))))
        fade = max(0.25, 1.0 - abs(dx) / (SWIPE_DISMISS_PX * 1.4))
        card_widget.set_opacity(fade)
        return True

    def _on_card_release(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventButton,
        item_id: int,
        card_widget: Gtk.Widget,
    ) -> bool:
        if event.button != 1 or self._swipe_item_id != item_id:
            return False
        dx = float(event.x_root) - self._swipe_start_x
        dy = float(event.y_root) - self._swipe_start_y
        was_active = self._swipe_active
        was_cancelled = self._swipe_cancelled
        self._reset_swipe()

        if was_active:
            if abs(dx) >= SWIPE_DISMISS_PX:
                self._dismiss_item(item_id)
            return True

        if not was_cancelled and abs(dx) < SWIPE_START_PX and abs(dy) < SWIPE_START_PX:
            item = self._store.get(item_id)
            if item is not None:
                self._open_item(item)
        return True

    def _on_card_grab_broken(
        self,
        _widget: Gtk.Widget,
        _event: Any,
        item_id: int,
    ) -> bool:
        if self._swipe_item_id == item_id:
            self._reset_swipe()
        return False
