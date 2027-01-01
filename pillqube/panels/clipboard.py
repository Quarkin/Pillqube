"""Clipboard panel: history strip, keyring sealing, search, pins, drag-out, preview, and X11 watcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

import cairo

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import CONFIG_DIR, CONFIG_FILE, DATA_DIR, PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Sizing & limits
CARD_W_PX = 132
CARD_RADIUS_PX = 14.0
THUMB_PX = 256
MAX_THUMBS = 24
MAX_TEXT_CHARS = 512 * 1024  # 512 KiB per text item
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per image
MAX_IMAGE_DIR_BYTES = 50 * 1024 * 1024  # 50 MiB total image folder cap
PREVIEW_CHARS = 400

# Timing (milliseconds)
CLIP_SETTLE_MS = 150
SAVE_EVERY_MS = 1000
CLEAR_CONFIRM_MS = 3000
SELF_WRITE_SUPPRESS_MS = 650
PASTE_DELAY_S = 0.18
WHEEL_STEP_PX = 60.0

DANGER = Rgba(0xFF, 0x45, 0x3A, 0xFF)
ON_ACCENT = Rgba(0x10, 0x10, 0x12, 0xFF)

_PLAIN_PNG_RE = re.compile(r"^[A-Za-z0-9_-]+\.png$")
_PRIVATE_HINTS: tuple[str, ...] = (
    "x-kde-passwordManagerHint",
    "org.nspasteboard.ConcealedType",
)
_TERMINAL_CLASSES: frozenset[str] = frozenset(
    (
        "gnome-terminal",
        "gnome-terminal-server",
        "mate-terminal",
        "xfce4-terminal",
        "konsole",
        "kitty",
        "alacritty",
        "terminator",
        "tilix",
        "xterm",
        "urxvt",
        "rxvt",
        "st",
        "wezterm",
        "foot",
        "warp",
        "guake",
        "tilda",
    )
)

# Selection target IDs for GTK file copy-back
_TARGET_URI_LIST = 1
_TARGET_GNOME_FILES = 2
_TARGET_TEXT = 3


def _now_unix_ms() -> int:
    return int(time.time() * 1000)


def _tick_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _clipboard_dir() -> Path:
    base = DATA_DIR / "clipboard"
    images = base / "images"
    images.mkdir(parents=True, exist_ok=True)
    for folder in (base, images):
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
    return base


def _history_path() -> Path:
    return _clipboard_dir() / "history.json"


def _images_dir() -> Path:
    return _clipboard_dir() / "images"


# --- Domain types & pure helpers ---


class ClipKind(str, Enum):
    TEXT = "text"
    LINK = "link"
    IMAGE = "image"
    FILES = "files"


_TABS: tuple[tuple[str, Optional[ClipKind]], ...] = (
    ("All", None),
    ("Text", ClipKind.TEXT),
    ("Links", ClipKind.LINK),
    ("Images", ClipKind.IMAGE),
    ("Files", ClipKind.FILES),
)

_KIND_ICONS: dict[ClipKind, str] = {
    ClipKind.TEXT: "text-x-generic-symbolic",
    ClipKind.LINK: "insert-link-symbolic",
    ClipKind.IMAGE: "image-x-generic-symbolic",
    ClipKind.FILES: "folder-symbolic",
}


@dataclass
class ClipItem:
    id: int
    kind: ClipKind
    text: Optional[str] = None
    files: list[str] = field(default_factory=list)
    image_file: Optional[str] = None
    image_hash: Optional[str] = None
    pinned: bool = False
    at_ms: int = 0
    private: bool = False
    app: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": int(self.id),
            "kind": self.kind.value,
            "text": self.text,
            "files": list(self.files),
            "image_file": self.image_file,
            "pinned": bool(self.pinned),
            "at_ms": int(self.at_ms),
            "private": bool(self.private),
            "app": self.app,
        }
        if self.image_hash:
            payload["image_hash"] = self.image_hash
        return payload

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[ClipItem]:
        if not isinstance(raw, dict):
            return None
        raw_id = raw.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            return None
        raw_kind = raw.get("kind")
        try:
            kind = ClipKind(raw_kind)
        except ValueError:
            return None

        text = raw.get("text")
        if text is not None and not isinstance(text, str):
            text = None

        raw_files = raw.get("files")
        files = (
            [f for f in raw_files if isinstance(f, str) and f]
            if isinstance(raw_files, list)
            else []
        )

        image_file = raw.get("image_file")
        if image_file is not None and not plain_name(image_file):
            # Drop entries with unsafe filenames rather than touching outside images/.
            return None

        image_hash = raw.get("image_hash")
        if image_hash is not None and not isinstance(image_hash, str):
            image_hash = None

        pinned = (
            bool(raw.get("pinned", False))
            if isinstance(raw.get("pinned", False), bool)
            else False
        )
        private = (
            bool(raw.get("private", False))
            if isinstance(raw.get("private", False), bool)
            else False
        )
        at_raw = raw.get("at_ms", 0)
        at_ms = at_raw if (isinstance(at_raw, int) and not isinstance(at_raw, bool)) else 0
        app = raw.get("app")
        if app is not None and (not isinstance(app, str) or not app.strip()):
            app = None

        if kind in (ClipKind.TEXT, ClipKind.LINK) and not text:
            return None
        if kind is ClipKind.IMAGE and not image_file:
            return None
        if kind is ClipKind.FILES and not files:
            return None

        return cls(
            id=raw_id,
            kind=kind,
            text=text,
            files=files,
            image_file=image_file,
            image_hash=image_hash,
            pinned=pinned,
            at_ms=max(0, at_ms),
            private=private,
            app=app,
        )


def plain_name(name: Any) -> bool:
    """Return True only for flat ``<name>.png`` filenames with no path separators."""
    return isinstance(name, str) and bool(_PLAIN_PNG_RE.fullmatch(name))


def accept_text(text: str) -> bool:
    """Reject empty or whitespace-only text and cap oversized payloads."""
    return bool(text) and bool(text.strip()) and len(text) <= MAX_TEXT_CHARS


def classify_text(text: str) -> ClipKind:
    """Treat a single-line ``http(s)://`` URL with a host as a link card."""
    stripped = text.strip()
    if not stripped or any(ch.isspace() for ch in stripped):
        return ClipKind.TEXT
    lower = stripped.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        parsed = urlparse(stripped)
        if parsed.netloc:
            return ClipKind.LINK
    return ClipKind.TEXT


def link_host(url: str) -> str:
    """Extract the display hostname from a URL, removing any leading ``www.``."""
    rest = url.split("://", 1)[1] if "://" in url else url
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if host.lower().startswith("www."):
        host = host[4:]
    return host or url


def relative_time(now_ms: int, at_ms: int) -> str:
    """Format a compact relative age string (``now``, ``3m``, ``5h``, ``3d``)."""
    seconds = max(0, now_ms - at_ms) // 1000
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86_400}d"


def clear_confirmed(armed_at_ms: Optional[int], now_ms: int) -> bool:
    """Return True when the clear button was armed within ``CLEAR_CONFIRM_MS``."""
    return armed_at_ms is not None and 0 <= (now_ms - armed_at_ms) <= CLEAR_CONFIRM_MS


def prune_images(
    entries: list[tuple[str, int, bool, int]],
    max_bytes: int,
) -> list[str]:
    """Return filenames to delete so total image storage stays within ``max_bytes``."""
    total = sum(size for _, size, _, _ in entries)
    if total <= max_bytes:
        return []
    candidates = sorted(
        (entry for entry in entries if not entry[2]),
        key=lambda e: e[3],
    )
    dropped: list[str] = []
    for filename, size, _pinned, _at_ms in candidates:
        if total <= max_bytes:
            break
        dropped.append(filename)
        total -= size
    return dropped


def _file_name(path: str) -> str:
    parts = re.split(r"[\\/]", path)
    return parts[-1] if parts else path


def _should_skip_app(app_name: Optional[str], skip_apps: list[str]) -> bool:
    if not app_name or not skip_apps:
        return False
    lower = app_name.lower()
    return any(entry.strip().lower() == lower for entry in skip_apps if entry.strip())


def _save_skip_apps_toml(skip_apps: list[str]) -> bool:
    """Update ``[clipboard] skip_apps = [...]`` in config.toml while keeping comments."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for skip_apps: %s", exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    array_toml = "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in skip_apps) + "]"
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(r"^\s*skip_apps\s*=")

    out: list[str] = []
    current_section = ""
    found_section = False
    replaced = False
    skip_brackets = 0

    for raw_line in lines:
        if skip_brackets > 0:
            code = raw_line.split("#", 1)[0]
            skip_brackets += code.count("[") - code.count("]")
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
            if current_section == "clipboard" and not replaced:
                out.append(f"skip_apps = {array_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "clipboard":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "clipboard" and not replaced and key_re.match(line):
            _, rhs = line.split("=", 1)
            code = rhs.split("#", 1)[0]
            depth = code.count("[") - code.count("]")
            if depth > 0:
                skip_brackets = depth
            out.append(f"skip_apps = {array_toml}{ending}")
            replaced = True
            continue

        out.append(raw_line)

    if current_section == "clipboard" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"skip_apps = {array_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[clipboard]{newline}skip_apps = {array_toml}{newline}")

    updated = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid skip_apps config update: %s", exc)
        return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not write skip_apps config: %s", exc)
        return False


def _decode_png_bytes(raw_bytes: bytes) -> Optional[GdkPixbuf.Pixbuf]:
    if not raw_bytes:
        return None
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    closed = False
    try:
        loader.write(raw_bytes)
        loader.close()
        closed = True
        return loader.get_pixbuf()
    except GLib.Error:
        return None
    finally:
        if not closed:
            try:
                loader.close()
            except GLib.Error:
                pass


def _load_image_pixbuf(image_file: str) -> Optional[GdkPixbuf.Pixbuf]:
    """Read a flat PNG inside ``images/`` (plain or keyring-sealed) into a Pixbuf."""
    if not plain_name(image_file):
        return None
    path = _images_dir() / image_file
    if not path.is_file():
        return None
    try:
        raw_bytes = kept.read(path)
    except kept.SealedFileError as exc:
        logger.warning("clipboard image %s is sealed and locked: %s", image_file, exc)
        return None
    except OSError:
        return None
    return _decode_png_bytes(raw_bytes)


# --- History store ---


class ClipStore:
    """Ordered clipboard history store with deduplication, pins, and search."""

    def __init__(self, max_items: int = 200, items: Optional[list[ClipItem]] = None) -> None:
        self.max_items = max(1, int(max_items))
        self.items: list[ClipItem] = list(items) if items is not None else []
        self._trim()

    @classmethod
    def load(cls, path: Path, max_items: int = 200) -> ClipStore:
        raw = kept.load(path, list, expected_type=list)
        parsed: list[ClipItem] = []
        for entry in raw:
            item = ClipItem.from_dict(entry)
            if item is not None:
                parsed.append(item)
        return cls(max_items=max_items, items=parsed)

    @classmethod
    def try_load_items(cls, path: Path) -> list[ClipItem]:
        raw = kept.try_load(path, list, expected_type=list)
        parsed: list[ClipItem] = []
        for entry in raw:
            item = ClipItem.from_dict(entry)
            if item is not None:
                parsed.append(item)
        return parsed

    def save(self, path: Path, *, seal: bool = False) -> None:
        # Only persist private items when the payload is actually encrypted.
        if seal:
            entries = [item.to_dict() for item in self.items]
        else:
            entries = [item.to_dict() for item in self.items if not item.private]
        kept.save(path, entries, seal=seal)

    def set_max(self, max_items: int) -> list[str]:
        self.max_items = max(1, int(max_items))
        return self._trim()

    def _trim(self) -> list[str]:
        dropped_files: list[str] = []
        while len(self.items) > self.max_items:
            idx = next(
                (i for i in range(len(self.items) - 1, -1, -1) if not self.items[i].pinned),
                None,
            )
            if idx is None:
                break
            removed = self.items.pop(idx)
            if removed.image_file:
                dropped_files.append(removed.image_file)
        return dropped_files

    def add(self, item: ClipItem) -> list[str]:
        """Insert ``item`` at the top, deduplicating matching entries and preserving pins."""
        dup_idx: Optional[int] = None
        for idx, existing in enumerate(self.items):
            if existing.kind is not item.kind:
                continue
            if item.kind in (ClipKind.TEXT, ClipKind.LINK):
                if existing.text == item.text and existing.private == item.private:
                    dup_idx = idx
                    break
            elif item.kind is ClipKind.FILES:
                if existing.files == item.files:
                    dup_idx = idx
                    break
            elif item.kind is ClipKind.IMAGE:
                if item.image_hash and existing.image_hash == item.image_hash:
                    dup_idx = idx
                    break

        dropped_files: list[str] = []
        if dup_idx is not None:
            old = self.items.pop(dup_idx)
            item.pinned = old.pinned
            if item.app is None:
                item.app = old.app
            if old.image_file and old.image_file != item.image_file:
                dropped_files.append(old.image_file)

        self.items.insert(0, item)
        dropped_files.extend(self._trim())
        return dropped_files

    def remove(self, item_id: int) -> Optional[str]:
        for idx, item in enumerate(self.items):
            if item.id == item_id:
                removed = self.items.pop(idx)
                return removed.image_file
        return None

    def pin(self, item_id: int, on: bool) -> bool:
        for item in self.items:
            if item.id == item_id:
                item.pinned = bool(on)
                return True
        return False

    def clear_unpinned(self) -> list[str]:
        kept_items: list[ClipItem] = []
        dropped_files: list[str] = []
        for item in self.items:
            if item.pinned:
                kept_items.append(item)
            elif item.image_file:
                dropped_files.append(item.image_file)
        self.items = kept_items
        return dropped_files

    def search(self, query: str, kind: Optional[ClipKind]) -> list[ClipItem]:
        """Filter items by tab and search query (never matches inside private items)."""
        needle = query.strip().lower()
        out: list[ClipItem] = []
        for item in self.items:
            if kind is not None and item.kind is not kind:
                continue
            if needle:
                if item.private:
                    continue
                if item.kind in (ClipKind.TEXT, ClipKind.LINK):
                    if needle not in (item.text or "").lower():
                        continue
                elif item.kind is ClipKind.FILES:
                    if not any(needle in path.lower() for path in item.files):
                        continue
                else:
                    continue
            out.append(item)
        return [it for it in out if it.pinned] + [it for it in out if not it.pinned]


# --- Lightweight X11 helpers (optional xdotool) ---


def _active_window_class() -> Optional[str]:
    """Return the active X11 window class name if ``xdotool`` is available."""
    if not shutil.which("xdotool"):
        return None
    try:
        proc = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowclassname"],
            capture_output=True,
            text=True,
            timeout=0.6,
            check=False,
        )
        if proc.returncode == 0:
            name = proc.stdout.strip()
            return name or None
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _send_paste_to_active_window() -> None:
    """Wait briefly for Pillqube to close, then send paste to the focused non-Pillqube window."""
    if not shutil.which("xdotool"):
        return
    time.sleep(PASTE_DELAY_S)
    try:
        wid_proc = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True,
            text=True,
            timeout=0.6,
            check=False,
        )
        if wid_proc.returncode != 0:
            return
        wid = wid_proc.stdout.strip()
        if not wid.isdigit():
            return

        pid_proc = subprocess.run(
            ["xdotool", "getwindowpid", wid],
            capture_output=True,
            text=True,
            timeout=0.6,
            check=False,
        )
        if pid_proc.returncode == 0 and pid_proc.stdout.strip() == str(os.getpid()):
            return

        cls_proc = subprocess.run(
            ["xdotool", "getwindowclassname", wid],
            capture_output=True,
            text=True,
            timeout=0.6,
            check=False,
        )
        win_cls = cls_proc.stdout.strip().lower() if cls_proc.returncode == 0 else ""
        combo = "ctrl+shift+v" if win_cls in _TERMINAL_CLASSES else "ctrl+v"
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "--window", wid, combo],
            capture_output=True,
            timeout=1.0,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("paste on click failed: %s", exc)


def _rounded_rect(
    cr: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
) -> None:
    if w <= 0 or h <= 0:
        return
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _scale_thumb(pixbuf: GdkPixbuf.Pixbuf, max_px: int = THUMB_PX) -> Optional[GdkPixbuf.Pixbuf]:
    w, h = pixbuf.get_width(), pixbuf.get_height()
    if w <= 0 or h <= 0:
        return None
    if w <= max_px and h <= max_px:
        return pixbuf
    scale = min(max_px / float(w), max_px / float(h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    return pixbuf.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)


def _uris_to_local_paths(uris: list[str]) -> list[str]:
    paths: list[str] = []
    for uri in uris:
        parsed = urlparse(uri.strip())
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            continue
        raw = url2pathname(parsed.path)
        if raw and "\x00" not in raw:
            paths.append(raw)
    return paths


# --- Clipboard Panel ---


class ClipPanel(BasePanel):
    """GTK 3 clipboard history tab with keyring sealing, X11 owner-change watching, and drag-out."""

    panel_id = PanelId.CLIPBOARD

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        cfg = self._clip_cfg()
        self._enabled: bool = cfg.enabled
        self._max_items: int = max(1, cfg.max_items)
        self._capture_private: bool = cfg.capture_private
        self._paste_on_click: bool = cfg.paste_on_click
        self._skip_apps: list[str] = list(cfg.skip_apps)

        self._store_locked: bool = False
        self._store: ClipStore = self._load_initial_store()
        self._next_id = self._compute_next_id()
        self._tab: Optional[ClipKind] = None
        self._paused: bool = False
        self._dirty: bool = False
        self._last_save_ms: int = 0
        self._clear_armed_ms: Optional[int] = None
        self._search_focused: bool = False
        self._menu_open: bool = False
        self._pressed_card_id: Optional[int] = None
        self._stopped: bool = False

        self._thumbs: dict[int, GdkPixbuf.Pixbuf] = {}
        self._suppress_until_ms: int = 0
        self._capture_seq: int = 0
        self._owned_files: list[str] = []

        self._clipboard: Optional[Gtk.Clipboard] = None
        self._owner_handler_id: Optional[int] = None
        self._file_owner_win: Optional[Gtk.Invisible] = None

        self._debounce_timer: Optional[int] = None
        self._save_timer: Optional[int] = None
        self._clear_timer: Optional[int] = None

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._strip_sig: Optional[tuple[Any, ...]] = None
        self._clear_armed_shown: Optional[bool] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

        self._setup_clipboard_listener()

    def _clip_cfg(self) -> config_mod.ClipboardCfg:
        cfg = getattr(self.app, "config", None)
        return cfg.clipboard if cfg is not None else config_mod.ClipboardCfg()

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _load_initial_store(self) -> ClipStore:
        path = _history_path()
        try:
            items = ClipStore.try_load_items(path)
            self._store_locked = False
            return ClipStore(max_items=self._max_items, items=items)
        except kept.SealedFileError as exc:
            logger.warning("clipboard history is sealed and locked: %s", exc)
            self._store_locked = True
            return ClipStore(max_items=self._max_items, items=[])
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(path)
                except OSError:
                    pass
            self._store_locked = False
            return ClipStore(max_items=self._max_items, items=[])

    def _try_unlock_store(self) -> bool:
        if not self._store_locked:
            return True
        path = _history_path()
        try:
            loaded_items = ClipStore.try_load_items(path)
        except kept.SealedFileError:
            return False
        except (OSError, ValueError) as exc:
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(path)
                except OSError:
                    pass
            self._store_locked = False
            return True

        session_items = list(self._store.items)
        used_ids = {it.id for it in loaded_items}
        next_free = max(used_ids, default=0) + 1
        old_thumbs = dict(self._thumbs)
        new_thumbs: dict[int, GdkPixbuf.Pixbuf] = {}

        merged_store = ClipStore(max_items=self._max_items, items=loaded_items)
        for s_item in reversed(session_items):
            old_id = s_item.id
            if s_item.id in used_ids:
                s_item.id = next_free
                next_free += 1
            used_ids.add(s_item.id)
            merged_store.add(s_item)
            if old_id in old_thumbs:
                new_thumbs[s_item.id] = old_thumbs[old_id]

        self._store = merged_store
        self._thumbs = new_thumbs
        self._store_locked = False
        self._next_id = self._compute_next_id()
        if session_items:
            self._dirty = True
            self._schedule_save()
        return True

    def _compute_next_id(self) -> int:
        highest = max((item.id for item in self._store.items), default=0)
        try:
            for entry in _images_dir().iterdir():
                if entry.suffix == ".png" and entry.stem.isdigit():
                    highest = max(highest, int(entry.stem))
        except OSError:
            pass
        return highest + 1

    # --- Clipboard watching (event-driven, zero polling) ---

    def _setup_clipboard_listener(self) -> None:
        if Gdk.Display.get_default() is None:
            return
        try:
            clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        except Exception as exc:  # noqa: BLE001
            logger.debug("clipboard unavailable: %s", exc)
            return
        if clip is None:
            return
        self._clipboard = clip
        self._owner_handler_id = clip.connect("owner-change", self._on_owner_change)

        # Hidden widget used strictly to serve file URIs when copying a Files card back.
        inv = Gtk.Invisible()
        sel_atom = Gdk.Atom.intern("CLIPBOARD", False)
        inv.selection_add_target(sel_atom, Gdk.Atom.intern("text/uri-list", False), _TARGET_URI_LIST)
        inv.selection_add_target(
            sel_atom, Gdk.Atom.intern("x-special/gnome-copied-files", False), _TARGET_GNOME_FILES
        )
        inv.selection_add_target(sel_atom, Gdk.Atom.intern("UTF8_STRING", False), _TARGET_TEXT)
        inv.selection_add_target(sel_atom, Gdk.Atom.intern("TEXT", False), _TARGET_TEXT)
        inv.connect("selection-get", self._on_file_selection_get)
        self._file_owner_win = inv

    def _on_owner_change(self, _clip: Gtk.Clipboard, _event: Any) -> None:
        if self._stopped or not self._enabled or self._paused:
            return
        if _tick_ms() < self._suppress_until_ms:
            return
        if self._debounce_timer is not None:
            GLib.source_remove(self._debounce_timer)
        self._debounce_timer = GLib.timeout_add(CLIP_SETTLE_MS, self._begin_capture)

    def _begin_capture(self) -> bool:
        self._debounce_timer = None
        if self._stopped or not self._enabled or self._paused or self._clipboard is None:
            return False
        if _tick_ms() < self._suppress_until_ms:
            return False

        self._capture_seq += 1
        seq = self._capture_seq
        app_name = _active_window_class()
        if _should_skip_app(app_name, self._skip_apps):
            return False

        def _on_targets(clip: Gtk.Clipboard, atoms: Any) -> None:
            if self._stopped or seq != self._capture_seq or not atoms:
                return
            target_names: set[str] = set()
            for atom in atoms:
                try:
                    name = atom.name()
                    if name:
                        target_names.add(name)
                except Exception:  # noqa: BLE001
                    continue

            is_private = any(hint in target_names for hint in _PRIVATE_HINTS)
            if is_private and not self._capture_private:
                return

            if "text/uri-list" in target_names:
                clip.request_uris(
                    lambda _c, uris: self._handle_uris(seq, uris, is_private, app_name)
                )
            elif any(
                t in target_names
                for t in ("image/png", "image/jpeg", "image/bmp", "image/tiff")
            ):
                clip.request_image(
                    lambda _c, pixbuf: self._handle_image(seq, pixbuf, is_private, app_name)
                )
            elif any(
                t in target_names
                for t in ("UTF8_STRING", "TEXT", "STRING", "text/plain", "text/plain;charset=utf-8")
            ):
                clip.request_text(
                    lambda _c, text: self._handle_text(seq, text, is_private, app_name)
                )

        try:
            self._clipboard.request_targets(_on_targets)
        except Exception as exc:  # noqa: BLE001
            logger.debug("clipboard target read failed: %s", exc)
        return False

    def _handle_uris(
        self,
        seq: int,
        uris: Any,
        is_private: bool,
        app_name: Optional[str],
    ) -> None:
        if self._stopped or seq != self._capture_seq or not uris:
            return
        paths = _uris_to_local_paths(list(uris))
        if not paths:
            return
        item = ClipItem(
            id=self._next_id,
            kind=ClipKind.FILES,
            files=paths,
            at_ms=_now_unix_ms(),
            private=is_private,
            app=app_name,
        )
        self._commit_item(item)

    def _handle_image(
        self,
        seq: int,
        pixbuf: Any,
        is_private: bool,
        app_name: Optional[str],
    ) -> None:
        if self._stopped or seq != self._capture_seq or pixbuf is None:
            return
        # Never store private images unsealed (or while the keyring is locked).
        if is_private and (not kept.has_sealer() or self._store_locked):
            return
        try:
            ok, png_bytes = pixbuf.save_to_bufferv("png", [], [])
        except GLib.Error as exc:
            logger.debug("clipboard image encode failed: %s", exc)
            return
        if not ok or not png_bytes or len(png_bytes) > MAX_IMAGE_BYTES:
            return

        raw_png = bytes(png_bytes)
        img_hash = hashlib.sha256(raw_png).hexdigest()
        img_dir = _images_dir()
        item_id = self._next_id
        while (img_dir / f"{item_id}.png").exists():
            item_id += 1
        img_name = f"{item_id}.png"
        target_path = img_dir / img_name
        try:
            kept.write(target_path, raw_png, seal=is_private)
        except kept.SealedFileError as exc:
            logger.warning("skipping private image (keyring unavailable): %s", exc)
            return
        except OSError as exc:
            logger.debug("clipboard image save failed: %s", exc)
            return

        self._next_id = item_id + 1
        if not is_private:
            thumb = _scale_thumb(pixbuf, THUMB_PX)
            if thumb is not None:
                self._cache_thumb(item_id, thumb)

        item = ClipItem(
            id=item_id,
            kind=ClipKind.IMAGE,
            image_file=img_name,
            image_hash=img_hash,
            at_ms=_now_unix_ms(),
            private=is_private,
            app=app_name,
        )
        self._commit_item(item, advance_id=False)

    def _handle_text(
        self,
        seq: int,
        text: Any,
        is_private: bool,
        app_name: Optional[str],
    ) -> None:
        if self._stopped or seq != self._capture_seq or not isinstance(text, str):
            return
        if not accept_text(text):
            return
        item = ClipItem(
            id=self._next_id,
            kind=classify_text(text),
            text=text,
            at_ms=_now_unix_ms(),
            private=is_private,
            app=app_name,
        )
        self._commit_item(item)

    def _commit_item(self, item: ClipItem, *, advance_id: bool = True) -> None:
        if advance_id:
            self._next_id += 1
        else:
            self._next_id = max(self._next_id, item.id + 1)
        dropped = self._store.add(item)
        if not self._store_locked:
            self._delete_image_files(dropped)
            self._prune_image_dir()
        if not item.private or kept.has_sealer():
            self._dirty = True
            self._schedule_save()
        if self._is_open and self._widget is not None:
            self._strip_sig = None
            self._refresh_strip()
            self._scroll_start()

    # --- Storage & thumbnail cache ---

    def _schedule_save(self) -> None:
        if not self._dirty or self._stopped or self._store_locked:
            return
        elapsed = _tick_ms() - self._last_save_ms
        if elapsed >= SAVE_EVERY_MS:
            self._save_now()
            return
        if self._save_timer is None:
            wait = max(50, SAVE_EVERY_MS - elapsed)
            self._save_timer = GLib.timeout_add(wait, self._on_save_timer)

    def _on_save_timer(self) -> bool:
        self._save_timer = None
        self._save_now()
        return False

    def _save_now(self) -> None:
        if self._save_timer is not None:
            GLib.source_remove(self._save_timer)
            self._save_timer = None
        if not self._dirty or self._store_locked:
            return
        path = _history_path()
        use_seal = kept.has_sealer() or kept.is_sealed_file(path)
        try:
            self._store.save(path, seal=use_seal)
            self._dirty = False
            self._last_save_ms = _tick_ms()
        except kept.SealedFileError as exc:
            logger.warning("clipboard save skipped (keyring locked): %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("clipboard save failed: %s", exc)

    def _delete_image_files(self, filenames: list[str]) -> None:
        base = _images_dir()
        for name in filenames:
            if not plain_name(name):
                continue
            try:
                (base / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _prune_image_dir(self) -> None:
        if self._store_locked:
            return
        base = _images_dir()
        entries: list[tuple[str, int, bool, int]] = []
        for item in self._store.items:
            if not item.image_file or not plain_name(item.image_file):
                continue
            try:
                size = (base / item.image_file).stat().st_size
            except OSError:
                size = 0
            entries.append((item.image_file, size, item.pinned, item.at_ms))

        dropped_names = prune_images(entries, MAX_IMAGE_DIR_BYTES)
        for name in dropped_names:
            for item in list(self._store.items):
                if item.image_file == name:
                    self._store.remove(item.id)
                    self._thumbs.pop(item.id, None)
                    self._dirty = True
            try:
                (base / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _cache_thumb(self, item_id: int, pixbuf: GdkPixbuf.Pixbuf) -> None:
        if len(self._thumbs) >= MAX_THUMBS:
            keep = {it.id for it in self._store.items[: MAX_THUMBS // 2]}
            self._thumbs = {k: v for k, v in self._thumbs.items() if k in keep}
        self._thumbs[item_id] = pixbuf

    def _get_thumb(self, item: ClipItem) -> Optional[GdkPixbuf.Pixbuf]:
        if item.kind is not ClipKind.IMAGE or item.private or not item.image_file:
            return None
        cached = self._thumbs.get(item.id)
        if cached is not None:
            return cached
        raw = _load_image_pixbuf(item.image_file)
        if raw is None:
            return None
        thumb = _scale_thumb(raw, THUMB_PX)
        if thumb is not None:
            self._cache_thumb(item.id, thumb)
        return thumb

    # --- Copy back & file selection owner ---

    def _on_file_selection_get(
        self,
        _widget: Gtk.Widget,
        selection_data: Gtk.SelectionData,
        info: int,
        _time: int,
    ) -> None:
        if not self._owned_files:
            return
        uris: list[str] = []
        for raw_path in self._owned_files:
            try:
                uris.append(Path(raw_path).as_uri())
            except ValueError:
                continue
        if info == _TARGET_URI_LIST and uris:
            selection_data.set_uris(uris)
        elif info == _TARGET_GNOME_FILES and uris:
            payload = ("copy\n" + "\n".join(uris)).encode("utf-8")
            selection_data.set(selection_data.get_target(), 8, payload)
        else:
            selection_data.set_text("\n".join(self._owned_files), -1)

    def _copy_back(self, item_id: int) -> bool:
        item = next((it for it in self._store.items if it.id == item_id), None)
        if item is None or self._clipboard is None:
            return False

        self._suppress_until_ms = _tick_ms() + SELF_WRITE_SUPPRESS_MS
        copied = False
        try:
            if item.kind in (ClipKind.TEXT, ClipKind.LINK):
                self._clipboard.set_text(item.text or "", -1)
                self._clipboard.store()
                copied = True
            elif item.kind is ClipKind.IMAGE and item.image_file and plain_name(item.image_file):
                pixbuf = _load_image_pixbuf(item.image_file)
                if pixbuf is not None:
                    self._clipboard.set_image(pixbuf)
                    self._clipboard.store()
                    copied = True
            elif item.kind is ClipKind.FILES and item.files:
                self._owned_files = list(item.files)
                if self._file_owner_win is not None and Gtk.selection_owner_set(
                    self._file_owner_win,
                    Gdk.Atom.intern("CLIPBOARD", False),
                    Gdk.CURRENT_TIME,
                ):
                    copied = True
                else:
                    self._clipboard.set_text("\n".join(item.files), -1)
                    self._clipboard.store()
                    copied = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("copy back failed: %s", exc)
            return False

        if not copied:
            return False

        for idx, existing in enumerate(self._store.items):
            if existing.id == item_id:
                bumped = self._store.items.pop(idx)
                bumped.at_ms = _now_unix_ms()
                self._store.items.insert(0, bumped)
                if not bumped.private or kept.has_sealer():
                    self._dirty = True
                    self._schedule_save()
                break
        return True

    # --- Theme & CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        card_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        card_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1A)
        pill_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1F)
        search_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        search_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x24)
        danger_bg = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x33)

        css = f"""
        .pq-clip-tab {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 12px;
            padding: 2px 8px;
            font-size: 11px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-clip-tab:hover {{
            background-color: {search_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-clip-tab-active {{
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-clip-search {{
            background-color: {search_bg.to_css()};
            border-radius: 13px;
            padding: 0 8px 0 7px;
            min-height: 24px;
        }}
        .pq-clip-search-active {{
            background-color: {search_active.to_css()};
        }}
        .pq-clip-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 11.5px;
            padding: 0;
            min-height: 20px;
        }}
        .pq-clip-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 11px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-clip-icon-btn:hover {{
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-clip-accent-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-clip-clear-armed {{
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
        .pq-clip-paused {{
            color: {theme.accent.to_css()};
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-clip-card {{
            background-color: {card_bg.to_css()};
            border-radius: 14px;
        }}
        .pq-clip-card-body:hover {{
            background-color: {card_hover.to_css()};
            border-radius: 14px 14px 0 0;
        }}
        .pq-clip-text {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
        }}
        .pq-clip-host {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 700;
        }}
        .pq-clip-url {{
            color: {theme.accent.to_css()};
            font-size: 10.5px;
        }}
        .pq-clip-sub {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
        }}
        .pq-clip-age {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
            font-weight: 600;
        }}
        .pq-clip-dots {{
            color: {theme.text.to_css()};
            font-size: 15px;
            font-weight: 700;
        }}
        .pq-clip-empty-title {{
            color: {theme.text.to_css()};
            font-size: 14px;
            font-weight: 700;
        }}
        .pq-clip-empty-sub {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("clipboard CSS update failed: %s", exc)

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

        # Header: filter tabs on the left; search, pause, clear on the right
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._tab_buttons: dict[Optional[ClipKind], Gtk.Button] = {}
        for label, kind in _TABS:
            btn = Gtk.Button(label=label)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-clip-tab")
            btn.connect("clicked", self._on_tab_clicked, kind)
            head.pack_start(btn, False, False, 0)
            self._tab_buttons[kind] = btn

        self._paused_lbl = Gtk.Label(label="Paused")
        self._paused_lbl.get_style_context().add_class("pq-clip-paused")
        self._paused_lbl.set_margin_start(4)
        self._paused_lbl.set_no_show_all(True)
        head.pack_start(self._paused_lbl, False, False, 0)

        self._clear_btn = Gtk.Button()
        self._clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.connect("clicked", self._on_clear_clicked)

        self._pause_btn = Gtk.Button()
        self._pause_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._pause_btn.set_focus_on_click(False)
        self._pause_btn.get_style_context().add_class("pq-clip-icon-btn")
        self._pause_btn.connect("clicked", self._on_toggle_pause)
        self._pause_icon = Gtk.Image()
        self._pause_btn.set_image(self._pause_icon)

        self._search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._search_box.get_style_context().add_class("pq-clip-search")
        search_icon = Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU)
        search_icon.set_pixel_size(12)
        self._search_entry = Gtk.Entry()
        self._search_entry.set_has_frame(False)
        self._search_entry.set_width_chars(10)
        self._search_entry.set_max_width_chars(14)
        self._search_entry.set_placeholder_text("Search")
        self._search_entry.get_style_context().add_class("pq-clip-entry")
        self._search_entry.connect("changed", self._on_search_changed)
        self._search_entry.connect("focus-in-event", self._on_search_focus_in)
        self._search_entry.connect("focus-out-event", self._on_search_focus_out)
        self._search_entry.connect("key-press-event", self._on_search_key_press)
        self._search_box.pack_start(search_icon, False, False, 0)
        self._search_box.pack_start(self._search_entry, True, True, 0)

        head.pack_end(self._clear_btn, False, False, 0)
        head.pack_end(self._pause_btn, False, False, 0)
        head.pack_end(self._search_box, False, False, 2)

        # Horizontal card strip
        self._strip_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._strip_box.set_valign(Gtk.Align.FILL)
        self._strip_scroll = Gtk.ScrolledWindow()
        self._strip_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._strip_scroll.set_overlay_scrolling(True)
        self._strip_scroll.add(self._strip_box)
        self._strip_scroll.add_events(Gdk.EventMask.SCROLL_MASK)
        self._strip_scroll.connect("scroll-event", self._on_strip_scroll)
        self._strip_scroll.set_no_show_all(True)

        # Empty state
        self._empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._empty_box.set_valign(Gtk.Align.CENTER)
        self._empty_box.set_halign(Gtk.Align.CENTER)
        self._empty_box.set_no_show_all(True)
        empty_icon = Gtk.Image.new_from_icon_name("edit-paste-symbolic", Gtk.IconSize.DIALOG)
        empty_icon.set_pixel_size(28)
        empty_icon.show()
        self._empty_title = Gtk.Label()
        self._empty_title.get_style_context().add_class("pq-clip-empty-title")
        self._empty_title.show()
        self._empty_sub = Gtk.Label()
        self._empty_sub.get_style_context().add_class("pq-clip-empty-sub")
        self._empty_sub.show()
        self._empty_box.pack_start(empty_icon, False, False, 2)
        self._empty_box.pack_start(self._empty_title, False, False, 0)
        self._empty_box.pack_start(self._empty_sub, False, False, 0)

        body_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body_holder.set_vexpand(True)
        body_holder.pack_start(self._empty_box, True, True, 0)
        body_holder.pack_start(self._strip_scroll, True, True, 0)

        root.pack_start(head, False, False, 0)
        root.pack_start(body_holder, True, True, 0)

        self._apply_css()
        root.show_all()
        self._sync_header()
        self._refresh_strip()
        return root

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._sync_cfg()
        if self._store_locked:
            self._try_unlock_store()
        self._theme_sig = None
        self._apply_css()
        self._strip_sig = None
        self._sync_header()
        self._refresh_strip()

    def on_close(self) -> None:
        super().on_close()
        self._release_search_focus()
        self._cancel_clear_arm()
        self._pressed_card_id = None
        self._save_now()

    def on_rest(self) -> None:
        if not self._is_open:
            self._thumbs.clear()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_cfg()
            self._theme_sig = None
            self._apply_css()
            if self._is_open and self._widget is not None:
                self._strip_sig = None
                self._refresh_strip()

    def holds_open(self) -> bool:
        if self._menu_open or self._search_focused:
            return True
        return self._widget is not None and self._search_entry.has_focus()

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_clear_arm()
        if self._debounce_timer is not None:
            GLib.source_remove(self._debounce_timer)
            self._debounce_timer = None
        self._save_now()
        if self._clipboard is not None and self._owner_handler_id is not None:
            try:
                self._clipboard.disconnect(self._owner_handler_id)
            except Exception:  # noqa: BLE001
                pass
            self._owner_handler_id = None
        if self._file_owner_win is not None:
            self._file_owner_win.destroy()
            self._file_owner_win = None
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    def _sync_cfg(self) -> None:
        cfg = self._clip_cfg()
        self._enabled = bool(cfg.enabled)
        self._capture_private = bool(cfg.capture_private)
        self._paste_on_click = bool(cfg.paste_on_click)
        self._skip_apps = list(cfg.skip_apps)
        if cfg.max_items != self._max_items:
            self._max_items = max(1, cfg.max_items)
            dropped = self._store.set_max(self._max_items)
            if dropped:
                if not self._store_locked:
                    self._delete_image_files(dropped)
                self._dirty = True
                self._schedule_save()

    # --- UI updates ---

    def _sync_header(self) -> None:
        if self._widget is None:
            return
        for kind, btn in self._tab_buttons.items():
            ctx = btn.get_style_context()
            if kind is self._tab:
                ctx.add_class("pq-clip-tab-active")
            else:
                ctx.remove_class("pq-clip-tab-active")

        self._paused_lbl.set_visible(self._paused)
        self._pause_icon.set_from_icon_name(
            "media-playback-start-symbolic" if self._paused else "media-playback-pause-symbolic",
            Gtk.IconSize.MENU,
        )
        p_ctx = self._pause_icon.get_style_context()
        if self._paused:
            p_ctx.add_class("pq-clip-accent-icon")
            self._pause_btn.set_tooltip_text("Resume clipboard capture")
        else:
            p_ctx.remove_class("pq-clip-accent-icon")
            self._pause_btn.set_tooltip_text("Pause clipboard capture")

        armed = clear_confirmed(self._clear_armed_ms, _tick_ms())
        if armed != self._clear_armed_shown:
            self._clear_armed_shown = armed
            child = self._clear_btn.get_child()
            if child is not None:
                self._clear_btn.remove(child)
                child.destroy()
            c_ctx = self._clear_btn.get_style_context()
            if armed:
                c_ctx.remove_class("pq-clip-icon-btn")
                c_ctx.add_class("pq-clip-clear-armed")
                self._clear_btn.add(Gtk.Label(label="Clear unpinned?"))
                self._clear_btn.set_tooltip_text("Click again to clear unpinned items")
            else:
                c_ctx.remove_class("pq-clip-clear-armed")
                c_ctx.add_class("pq-clip-icon-btn")
                self._clear_btn.add(
                    Gtk.Image.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
                )
                self._clear_btn.set_tooltip_text("Clear unpinned items")
            self._clear_btn.show_all()

    def _refresh_strip(self) -> None:
        if self._widget is None:
            return
        query = self._search_entry.get_text()
        shown = self._store.search(query, self._tab)

        if not shown:
            self._strip_sig = ()
            _clear_children(self._strip_box)
            self._strip_scroll.hide()
            if self._store_locked and not query.strip():
                self._empty_title.set_text("Clipboard history is locked")
                self._empty_sub.set_text("Unlock your keyring and reopen this tab to restore it")
            elif query.strip():
                self._empty_title.set_text("No matches")
                self._empty_sub.set_text("Try another word, or another tab")
            else:
                self._empty_title.set_text("Nothing copied yet")
                self._empty_sub.set_text(
                    "Copy text, links, pictures or files and they show up here"
                )
            self._empty_box.show()
            return

        self._empty_box.hide()
        self._strip_scroll.show()

        now_ms = _now_unix_ms()
        sig = (
            self._tab,
            query,
            self._store_locked,
            tuple(
                (it.id, it.pinned, it.private, relative_time(now_ms, it.at_ms), it.app)
                for it in shown
            ),
        )
        if sig == self._strip_sig:
            return
        self._strip_sig = sig

        _clear_children(self._strip_box)
        for item in shown:
            self._strip_box.pack_start(self._build_card(item, now_ms), False, False, 0)
        self._strip_box.show_all()

    def _build_card(self, item: ClipItem, now_ms: int) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.set_size_request(CARD_W_PX, -1)
        card.get_style_context().add_class("pq-clip-card")

        # Clickable & draggable body area (separate from footer buttons)
        body_evt = Gtk.EventBox()
        body_evt.set_visible_window(True)
        body_evt.set_above_child(False)
        body_evt.get_style_context().add_class("pq-clip-card-body")
        body_evt.set_vexpand(True)
        body_evt.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        body_evt.connect("button-press-event", self._on_card_button_press, item)
        body_evt.connect("button-release-event", self._on_card_clicked, item.id)

        # Never expose private items via drag-and-drop URIs or text.
        if not item.private:
            if item.kind in (ClipKind.TEXT, ClipKind.LINK):
                body_evt.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [], Gdk.DragAction.COPY)
                body_evt.drag_source_add_text_targets()
            else:
                body_evt.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [], Gdk.DragAction.COPY)
                body_evt.drag_source_add_uri_targets()
            body_evt.connect("drag-begin", self._on_card_drag_begin)
            body_evt.connect("drag-data-get", self._on_card_drag_get, item)

        content = self._build_card_body(item)
        body_evt.add(content)
        card.pack_start(body_evt, True, True, 0)

        # Footer: kind icon + relative age on left; skip-app, pin, delete on right
        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        foot.set_margin_start(8)
        foot.set_margin_end(5)
        foot.set_margin_top(2)
        foot.set_margin_bottom(4)

        kind_img = Gtk.Image.new_from_icon_name(_KIND_ICONS[item.kind], Gtk.IconSize.MENU)
        kind_img.set_pixel_size(11)
        age_lbl = Gtk.Label(label=relative_time(now_ms, item.at_ms))
        age_lbl.get_style_context().add_class("pq-clip-age")
        age_lbl.set_margin_start(2)
        foot.pack_start(kind_img, False, False, 0)
        foot.pack_start(age_lbl, False, False, 0)

        del_btn = Gtk.Button()
        del_btn.set_relief(Gtk.ReliefStyle.NONE)
        del_btn.set_focus_on_click(False)
        del_btn.get_style_context().add_class("pq-clip-icon-btn")
        del_btn.set_tooltip_text("Delete")
        del_img = Gtk.Image.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
        del_img.set_pixel_size(11)
        del_btn.set_image(del_img)
        del_btn.connect("clicked", self._on_delete_clicked, item.id)

        pin_btn = Gtk.Button()
        pin_btn.set_relief(Gtk.ReliefStyle.NONE)
        pin_btn.set_focus_on_click(False)
        pin_btn.get_style_context().add_class("pq-clip-icon-btn")
        pin_btn.set_tooltip_text("Unpin" if item.pinned else "Pin")
        pin_img = Gtk.Image.new_from_icon_name("view-pin-symbolic", Gtk.IconSize.MENU)
        pin_img.set_pixel_size(11)
        if item.pinned:
            pin_img.get_style_context().add_class("pq-clip-accent-icon")
        pin_btn.set_image(pin_img)
        pin_btn.connect("clicked", self._on_pin_clicked, item.id, not item.pinned)

        foot.pack_end(del_btn, False, False, 0)
        foot.pack_end(pin_btn, False, False, 0)

        if item.app:
            skip_btn = Gtk.Button()
            skip_btn.set_relief(Gtk.ReliefStyle.NONE)
            skip_btn.set_focus_on_click(False)
            skip_btn.get_style_context().add_class("pq-clip-icon-btn")
            skip_btn.set_tooltip_text(f"Ignore future copies from {item.app}")
            skip_img = Gtk.Image.new_from_icon_name(
                "action-unavailable-symbolic", Gtk.IconSize.MENU
            )
            skip_img.set_pixel_size(11)
            skip_btn.set_image(skip_img)
            skip_btn.connect("clicked", self._on_skip_app_clicked, item.id)
            foot.pack_end(skip_btn, False, False, 0)

        card.pack_end(foot, False, False, 0)
        return card

    def _build_card_body(self, item: ClipItem) -> Gtk.Widget:
        if item.private:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.set_margin_start(10)
            box.set_margin_end(10)
            box.set_margin_top(10)
            box.set_margin_bottom(4)
            lock = Gtk.Image.new_from_icon_name("changes-prevent-symbolic", Gtk.IconSize.MENU)
            lock.set_halign(Gtk.Align.START)
            lock.get_style_context().add_class("pq-clip-accent-icon")
            dots = Gtk.Label(label="\u2022" * 8)
            dots.set_xalign(0.0)
            dots.get_style_context().add_class("pq-clip-dots")
            label_text = (
                "Hidden picture. Click to copy it again."
                if item.kind is ClipKind.IMAGE
                else "Hidden (password). Click to copy it again."
            )
            hint = Gtk.Label(label=label_text)
            hint.set_xalign(0.0)
            hint.set_line_wrap(True)
            hint.get_style_context().add_class("pq-clip-sub")
            box.pack_start(lock, False, False, 0)
            box.pack_start(dots, False, False, 0)
            box.pack_start(hint, False, False, 0)
            return box

        if item.kind is ClipKind.IMAGE:
            thumb = self._get_thumb(item)
            if thumb is None:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                box.set_valign(Gtk.Align.CENTER)
                box.set_halign(Gtk.Align.CENTER)
                img = Gtk.Image.new_from_icon_name(
                    "image-x-generic-symbolic", Gtk.IconSize.LARGE_TOOLBAR
                )
                box.pack_start(img, False, False, 0)
                return box
            area = Gtk.DrawingArea()
            area.set_size_request(CARD_W_PX - 8, 96)
            area.set_margin_start(4)
            area.set_margin_end(4)
            area.set_margin_top(4)
            area.connect("draw", self._draw_card_thumb, thumb)
            return area

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(4)

        if item.kind is ClipKind.TEXT:
            preview = (item.text or "").strip()[:PREVIEW_CHARS]
            lbl = Gtk.Label(label=preview)
            lbl.set_xalign(0.0)
            lbl.set_yalign(0.0)
            lbl.set_line_wrap(True)
            lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_lines(6)
            lbl.get_style_context().add_class("pq-clip-text")
            box.pack_start(lbl, True, True, 0)
            return box

        if item.kind is ClipKind.LINK:
            url = (item.text or "").strip()
            icon = Gtk.Image.new_from_icon_name("insert-link-symbolic", Gtk.IconSize.MENU)
            icon.set_halign(Gtk.Align.START)
            icon.get_style_context().add_class("pq-clip-accent-icon")
            host = Gtk.Label(label=link_host(url))
            host.set_xalign(0.0)
            host.set_ellipsize(Pango.EllipsizeMode.END)
            host.get_style_context().add_class("pq-clip-host")
            url_lbl = Gtk.Label(label=url)
            url_lbl.set_xalign(0.0)
            url_lbl.set_yalign(0.0)
            url_lbl.set_line_wrap(True)
            url_lbl.set_line_wrap_mode(Pango.WrapMode.CHAR)
            url_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            url_lbl.set_lines(4)
            url_lbl.get_style_context().add_class("pq-clip-url")
            box.pack_start(icon, False, False, 0)
            box.pack_start(host, False, False, 0)
            box.pack_start(url_lbl, True, True, 0)
            return box

        # ClipKind.FILES
        first_path = item.files[0] if item.files else ""
        gicon = self._file_icon(first_path)
        img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.DND)
        img.set_halign(Gtk.Align.START)
        name_lbl = Gtk.Label(label=_file_name(first_path))
        name_lbl.set_xalign(0.0)
        name_lbl.set_line_wrap(True)
        name_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_lines(2)
        name_lbl.get_style_context().add_class("pq-clip-text")
        box.pack_start(img, False, False, 0)
        box.pack_start(name_lbl, False, False, 0)
        if len(item.files) > 1:
            more = Gtk.Label(label=f"+{len(item.files) - 1} more")
            more.set_xalign(0.0)
            more.get_style_context().add_class("pq-clip-sub")
            box.pack_start(more, False, False, 0)
        return box

    def _file_icon(self, path: str) -> Gio.Icon:
        try:
            ctype, _uncertain = Gio.content_type_guess(path, None)
            if ctype:
                return Gio.content_type_get_icon(ctype)
        except Exception:  # noqa: BLE001
            pass
        return Gio.ThemedIcon.new("text-x-generic-symbolic")

    def _draw_card_thumb(
        self,
        widget: Gtk.DrawingArea,
        cr: cairo.Context,
        pixbuf: GdkPixbuf.Pixbuf,
    ) -> bool:
        alloc_w = float(widget.get_allocated_width())
        alloc_h = float(widget.get_allocated_height())
        if alloc_w <= 1.0 or alloc_h <= 1.0:
            return False

        pw = float(pixbuf.get_width())
        ph = float(pixbuf.get_height())
        if pw <= 0.0 or ph <= 0.0:
            return False

        scale = max(alloc_w / pw, alloc_h / ph)
        draw_w = pw * scale
        draw_h = ph * scale
        ox = (alloc_w - draw_w) / 2.0
        oy = (alloc_h - draw_h) / 2.0

        cr.save()
        _rounded_rect(cr, 0.0, 0.0, alloc_w, alloc_h, CARD_RADIUS_PX - 4.0)
        cr.clip()
        cr.translate(ox, oy)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0.0, 0.0)
        cr.paint()
        cr.restore()
        return False

    # --- Preview & context menu ---

    def _preview_target(self, item: ClipItem) -> tuple[Optional[Path], list[Path]]:
        if item.private:
            return (None, [])
        if item.kind is ClipKind.IMAGE and item.image_file and plain_name(item.image_file):
            target = _images_dir() / item.image_file
            return (target, [target]) if target.is_file() else (None, [])
        if item.kind is ClipKind.FILES and item.files:
            existing = [Path(p) for p in item.files if Path(p).exists()]
            return (existing[0], existing) if existing else (None, [])
        return (None, [])

    def _open_preview(self, item: ClipItem) -> None:
        target, siblings = self._preview_target(item)
        if target is None:
            return
        try:
            from pillqube.preview import preview_file

            preview_file(target, siblings=siblings, theme=self._theme())
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not open preview: %s", exc)

    def _show_card_menu(self, event: Gdk.EventButton, item: ClipItem) -> None:
        menu = Gtk.Menu()

        copy_item = Gtk.MenuItem(label="Copy")
        copy_item.connect("activate", lambda _w, iid=item.id: self._activate_card(iid))
        menu.append(copy_item)

        target, _sibs = self._preview_target(item)
        if target is not None:
            prv_item = Gtk.MenuItem(label="Quick Preview")
            prv_item.connect("activate", lambda _w, it=item: self._open_preview(it))
            menu.append(prv_item)

        pin_item = Gtk.MenuItem(label="Unpin" if item.pinned else "Pin")
        pin_item.connect(
            "activate",
            lambda _w, iid=item.id, p=(not item.pinned): self._on_pin_clicked(None, iid, p),
        )
        menu.append(pin_item)

        if item.app:
            skip_item = Gtk.MenuItem(label=f"Ignore future copies from {item.app}")
            skip_item.connect(
                "activate", lambda _w, iid=item.id: self._on_skip_app_clicked(None, iid)
            )
            menu.append(skip_item)

        menu.append(Gtk.SeparatorMenuItem())

        del_item = Gtk.MenuItem(label="Delete")
        del_item.connect("activate", lambda _w, iid=item.id: self._on_delete_clicked(None, iid))
        menu.append(del_item)

        self._menu_open = True
        menu.connect("deactivate", lambda _m: setattr(self, "_menu_open", False))
        menu.show_all()
        menu.popup_at_pointer(event)

    # --- Helpers ---

    def _scroll_start(self) -> None:
        if self._widget is None:
            return
        adj = self._strip_scroll.get_hadjustment()
        if adj is not None:
            adj.set_value(0.0)

    def _release_search_focus(self) -> None:
        self._search_focused = False
        if self._widget is None:
            return
        self._search_box.get_style_context().remove_class("pq-clip-search-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._search_entry.has_focus():
            toplevel.set_focus(None)

    def _cancel_clear_arm(self) -> None:
        self._clear_armed_ms = None
        if self._clear_timer is not None:
            GLib.source_remove(self._clear_timer)
            self._clear_timer = None

    def _on_clear_timeout(self) -> bool:
        self._clear_timer = None
        self._clear_armed_ms = None
        self._sync_header()
        return False

    def _activate_card(self, item_id: int) -> None:
        self._release_search_focus()
        if self._copy_back(item_id):
            self._strip_sig = None
            self._refresh_strip()
            if self._paste_on_click and shutil.which("xdotool"):
                if hasattr(self.app, "collapse"):
                    self.app.collapse()
                run_background(_send_paste_to_active_window)

    # --- Widget callbacks ---

    def _on_tab_clicked(self, _button: Gtk.Button, kind: Optional[ClipKind]) -> None:
        self._tab = kind
        self._scroll_start()
        self._sync_header()
        self._refresh_strip()

    def _on_toggle_pause(self, _button: Gtk.Button) -> None:
        self._paused = not self._paused
        self._sync_header()

    def _on_clear_clicked(self, _button: Gtk.Button) -> None:
        now = _tick_ms()
        if not clear_confirmed(self._clear_armed_ms, now):
            self._cancel_clear_arm()
            self._clear_armed_ms = now
            self._clear_timer = GLib.timeout_add(CLEAR_CONFIRM_MS + 50, self._on_clear_timeout)
            self._sync_header()
            return

        self._cancel_clear_arm()
        dropped = self._store.clear_unpinned()
        if not self._store_locked:
            self._delete_image_files(dropped)
            self._dirty = True
            self._save_now()
        self._thumbs.clear()
        self._strip_sig = None
        self._sync_header()
        self._refresh_strip()

    def _on_search_changed(self, _entry: Gtk.Entry) -> None:
        self._scroll_start()
        self._refresh_strip()

    def _on_search_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._search_focused = True
        self._search_box.get_style_context().add_class("pq-clip-search-active")
        return False

    def _on_search_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._search_focused = False
        self._search_box.get_style_context().remove_class("pq-clip-search-active")
        return False

    def _on_search_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            if self._search_entry.get_text():
                self._search_entry.set_text("")
            else:
                self._release_search_focus()
            return True
        return False

    def _on_strip_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        adj = self._strip_scroll.get_hadjustment()
        if adj is None:
            return False
        delta = 0.0
        if event.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            delta = -WHEEL_STEP_PX
        elif event.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            delta = WHEEL_STEP_PX
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = event.get_scroll_deltas()
            if ok:
                primary = dx if abs(dx) > abs(dy) else dy
                delta = primary * WHEEL_STEP_PX
        if delta == 0.0:
            return False
        limit = max(0.0, adj.get_upper() - adj.get_page_size())
        adj.set_value(max(0.0, min(limit, adj.get_value() + delta)))
        return True

    def _on_card_button_press(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventButton,
        item: ClipItem,
    ) -> bool:
        if event.button == 3:
            self._pressed_card_id = None
            self._show_card_menu(event, item)
            return True
        if event.button == 1:
            self._pressed_card_id = item.id
        return False

    def _on_card_drag_begin(self, _widget: Gtk.Widget, _ctx: Gdk.DragContext) -> None:
        self._pressed_card_id = None

    def _on_card_clicked(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventButton,
        item_id: int,
    ) -> bool:
        if event.button != 1 or self._pressed_card_id != item_id:
            return False
        self._pressed_card_id = None
        self._activate_card(item_id)
        return True

    def _on_card_drag_get(
        self,
        _widget: Gtk.Widget,
        _ctx: Gdk.DragContext,
        selection: Gtk.SelectionData,
        _info: int,
        _time: int,
        item: ClipItem,
    ) -> None:
        if item.private:
            return
        if item.kind in (ClipKind.TEXT, ClipKind.LINK):
            selection.set_text(item.text or "", -1)
        elif item.kind is ClipKind.FILES:
            uris: list[str] = []
            for p in item.files:
                try:
                    uris.append(Path(p).as_uri())
                except ValueError:
                    continue
            if uris:
                selection.set_uris(uris)
        elif item.kind is ClipKind.IMAGE and item.image_file and plain_name(item.image_file):
            img_path = _images_dir() / item.image_file
            if img_path.is_file() and not kept.is_sealed_file(img_path):
                selection.set_uris([img_path.as_uri()])

    def _on_pin_clicked(self, _button: Any, item_id: int, pin_on: bool) -> None:
        if self._store.pin(item_id, pin_on):
            if not self._store_locked:
                self._dirty = True
                self._schedule_save()
            self._strip_sig = None
            self._refresh_strip()

    def _on_delete_clicked(self, _button: Any, item_id: int) -> None:
        dropped = self._store.remove(item_id)
        if dropped and not self._store_locked:
            self._delete_image_files([dropped])
        self._thumbs.pop(item_id, None)
        if not self._store_locked:
            self._dirty = True
            self._schedule_save()
        self._strip_sig = None
        self._refresh_strip()

    def _on_skip_app_clicked(self, _button: Any, item_id: int) -> None:
        item = next((it for it in self._store.items if it.id == item_id), None)
        if item is None or not item.app:
            return
        app_name = item.app
        if not _should_skip_app(app_name, self._skip_apps):
            self._skip_apps.append(app_name)
            if _save_skip_apps_toml(self._skip_apps):
                if hasattr(self.app, "reload_config"):
                    self.app.reload_config()

        dropped_files: list[str] = []
        for existing in list(self._store.items):
            if not existing.pinned and existing.app == app_name:
                removed_file = self._store.remove(existing.id)
                if removed_file:
                    dropped_files.append(removed_file)
                self._thumbs.pop(existing.id, None)
        if not self._store_locked:
            self._delete_image_files(dropped_files)
            self._dirty = True
            self._schedule_save()
        self._strip_sig = None
        self._refresh_strip()
