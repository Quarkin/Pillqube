"""Search panel: apps, open windows, settings, local files, math, and safe web fallback."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import Enum
import logging
import math
import operator
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional
import urllib.parse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import DATA_DIR, PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Sizing & limits
RECENT_FILENAME = "search.json"
MAX_RECENT = 10
RECENT_COLS = 2
MAX_APPS_SHOWN = 6
MAX_WINDOWS_PER_APP = 3
MAX_PAGES_SHOWN = 4
MAX_FILES_SHOWN = 12
MAX_SCAN_ENTRIES = 8000
MAX_SCAN_DEPTH = 4
SCAN_TIME_LIMIT_S = 1.2
FILE_DEBOUNCE_MS = 150
MOST_TYPED_CHARS = 1024
ICON_PX = 18
WEB_SEARCH_URL = "https://www.google.com/search?q="

_SKIP_DIRS: frozenset[str] = frozenset(
    (
        ".git",
        ".cache",
        ".local",
        ".config",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mozilla",
        ".thunderbird",
        ".cargo",
        ".rustup",
        ".npm",
        "target",
    )
)

_GENERIC_EXES: frozenset[str] = frozenset(
    (
        "env",
        "sh",
        "bash",
        "zsh",
        "dash",
        "python",
        "python3",
        "perl",
        "ruby",
        "java",
        "mono",
        "node",
        "electron",
        "flatpak",
        "snap",
        "xdg-open",
        "gtk-launch",
    )
)

_WID_RE = re.compile(r"^(?:0x[0-9a-fA-F]+|\d+)$")
_DATE_LIKE_RE = re.compile(r"^\d{1,4}[-/]\d{1,2}[-/]\d{1,4}$")
_WORD_SPLIT_RE = re.compile(r"[\s\-_.\/]+")
_PCT_ADD_SUB_RE = re.compile(r"^(.+?)\s*([+-])\s*(\d+(?:\.\d+)?)\s*%\s*$")
_PCT_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%(?!\s*[\d.(+-])")

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

# Built-in Linux settings pages: (display name, keywords, cinnamon module, gnome panel)
_SETTINGS_PAGES: tuple[tuple[str, str, str, str], ...] = (
    ("Display", "monitor screen resolution brightness refresh rate", "display", "display"),
    ("Sound", "volume audio speaker microphone output input", "sound", "sound"),
    ("Network", "internet ethernet proxy vpn connection", "network", "network"),
    ("Wi-Fi", "wireless network wifi hotspot ssid", "network", "wifi"),
    ("Bluetooth", "bluetooth headphones speaker pairing", "bluetooth", "bluetooth"),
    ("Power Management", "battery power suspend sleep lid", "power", "power"),
    ("Keyboard", "shortcuts layout typing repeat", "keyboard", "keyboard"),
    ("Mouse & Touchpad", "pointer cursor scroll sensitivity", "mouse", "mouse"),
    ("Themes", "appearance dark light style icons", "themes", "appearance"),
    ("Backgrounds", "wallpaper desktop picture background", "backgrounds", "background"),
    ("Effects", "animations window transitions", "effects", ""),
    ("Notifications", "alerts banners popups do not disturb", "notifications", "notifications"),
    ("Privacy", "security lock history location", "privacy", "privacy"),
    ("Users & Groups", "account password login", "user", "users"),
    ("Date & Time", "clock timezone calendar", "calendar", "datetime"),
    ("Accessibility", "magnifier screen reader contrast keyboard", "universal-access", "universal-access"),
    ("Preferred Applications", "default browser mail editor", "default", "default-apps"),
    ("System Info", "about hardware os version memory cpu", "info", "info-overview"),
    ("Startup Applications", "autostart boot login programs", "startup", ""),
    ("Windows", "focus tiling titlebar buttons", "windows", ""),
    ("Workspaces", "virtual desktops switcher", "workspaces", ""),
    ("Printers", "print scanner queue", "printers", "printers"),
    ("Fonts", "text typeface scaling size", "fonts", ""),
    ("Hot Corner", "corners overview gesture", "hotcorner", ""),
    ("Screensaver", "lock screen timeout blank", "screensaver", "screen"),
    ("Applets", "panel widgets taskbar", "applets", ""),
    ("Desklets", "desktop widgets", "desklets", ""),
    ("Extensions", "addons cinnamon extensions", "extensions", ""),
)


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


# --- Domain types ---


class TargetKind(str, Enum):
    APP = "app"
    WINDOW = "window"
    FILE = "file"
    PAGE = "page"
    ANSWER = "answer"
    WEB = "web"


class Only(str, Enum):
    APPS = "apps"
    FILES = "files"
    SETTINGS = "settings"

    @property
    def label(self) -> str:
        return {
            Only.APPS: "Apps",
            Only.FILES: "Files",
            Only.SETTINGS: "Settings",
        }[self]

    def fits(self, target: Target) -> bool:
        if self is Only.APPS:
            return target.kind in (TargetKind.APP, TargetKind.WINDOW)
        if self is Only.FILES:
            return target.kind is TargetKind.FILE
        return target.kind is TargetKind.PAGE


@dataclass(frozen=True)
class Target:
    kind: TargetKind
    value: str
    extra: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind.value,
            "value": self.value,
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Target]:
        if not isinstance(raw, dict):
            return None
        try:
            kind = TargetKind(raw.get("kind"))
        except ValueError:
            return None
        val = raw.get("value")
        if not isinstance(val, str) or not val:
            return None
        extra = raw.get("extra", "")
        return cls(kind=kind, value=val, extra=extra if isinstance(extra, str) else "")


@dataclass(frozen=True)
class Found:
    name: str
    detail: str
    target: Target
    icon_str: Optional[str] = None
    app_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "detail": self.detail,
            "target": self.target.to_dict(),
            "icon_str": self.icon_str,
            "app_id": self.app_id,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Found]:
        if not isinstance(raw, dict):
            return None
        name = raw.get("name")
        target = Target.from_dict(raw.get("target"))
        if not isinstance(name, str) or not name.strip() or target is None:
            return None
        if target.kind in (TargetKind.WINDOW, TargetKind.ANSWER):
            return None
        detail = raw.get("detail", "")
        icon_str = raw.get("icon_str")
        app_id = raw.get("app_id", "")
        return cls(
            name=name.strip(),
            detail=detail if isinstance(detail, str) else "",
            target=target,
            icon_str=icon_str if isinstance(icon_str, str) else None,
            app_id=app_id if isinstance(app_id, str) else "",
        )


@dataclass(frozen=True)
class AppItem:
    name: str
    desktop_id: str
    exe: str = ""
    generic_name: str = ""
    keywords: str = ""
    icon_str: Optional[str] = None


@dataclass(frozen=True)
class WindowItem:
    wid: str
    title: str
    wm_class: str
    pid: str


# --- Pure calculator, scoring & history store ---


def eval_math(raw: str) -> Optional[str]:
    """Safely evaluate basic arithmetic, percentages (``200*15%``, ``200+10%``), and powers."""
    text = raw.strip()
    if not text or len(text) > 128 or _DATE_LIKE_RE.fullmatch(text):
        return None
    normalized = text.replace("×", "*").replace("÷", "/").replace("−", "-")
    if not any(ch in normalized for ch in "+-*/%^"):
        return None
    if not re.fullmatch(r"[\d\s+\-*/%.()^]+", normalized):
        return None

    # Rewrite natural percentages (e.g. "200 + 10%" -> "(200) + ((200) * (10 / 100))").
    pct_match = _PCT_ADD_SUB_RE.fullmatch(normalized)
    if pct_match and "%" not in pct_match.group(1):
        lhs, op_ch, pct_val = pct_match.groups()
        normalized = f"({lhs}) {op_ch} (({lhs}) * ({pct_val} / 100))"
    elif "%" in normalized:
        normalized = _PCT_TOKEN_RE.sub(r"(\1/100)", normalized)

    normalized = normalized.replace("^", "**")

    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError:
        return None

    has_binop = False
    nodes = 0

    def _eval(node: ast.AST) -> float | int:
        nonlocal has_binop, nodes
        nodes += 1
        if nodes > 64:
            raise ValueError("expression too complex")
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)
        ):
            val = node.value
            if abs(val) > 1e18 or not math.isfinite(float(val)):
                raise ValueError("value out of range")
            return val
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            has_binop = True
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 64 or (abs(left) > 1000 and abs(right) > 10):
                    raise ValueError("exponent too large")
            if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
                raise ZeroDivisionError
            res = _BIN_OPS[type(node.op)](left, right)
            if not isinstance(res, (int, float)) or isinstance(res, bool):
                raise ValueError("unsupported result")
            if isinstance(res, int) and res.bit_length() > 64:
                raise ValueError("integer overflow")
            if not math.isfinite(float(res)) or abs(res) > 1e18:
                raise ValueError("result out of range")
            return res
        raise ValueError("unsupported syntax")

    try:
        result = _eval(tree)
    except (ValueError, ZeroDivisionError, OverflowError, TypeError):
        return None

    if not has_binop:
        return None
    if isinstance(result, float):
        if result.is_integer() and abs(result) < 1e15:
            return str(int(result))
        return f"{result:.10g}"
    return str(result)


def score_match(name: str, query: str, extra: str = "") -> Optional[int]:
    """Rank how strongly ``name`` (and optional ``extra`` keywords) matches ``query``."""
    q = query.strip().lower()
    if not q:
        return None
    n = name.lower()
    if n == q:
        return 1000
    if n.startswith(q):
        return max(700, 860 - min(120, len(n) - len(q)))

    words = [w for w in _WORD_SPLIT_RE.split(n) if w]
    if any(w.startswith(q) for w in words):
        return max(520, 650 - min(100, len(n)))

    idx = n.find(q)
    if idx != -1:
        return max(340, 480 - idx * 3 - min(80, len(n)))

    tokens = q.split()
    if len(tokens) > 1:
        combined = f"{n} {extra.lower()}" if extra else n
        if all(tok in combined for tok in tokens):
            return 300

    if extra:
        ex = extra.lower()
        if q in ex:
            return 220
    return None


def _short_parent_dir(path_str: str) -> str:
    parent = Path(path_str).parent
    home = str(Path.home())
    raw = str(parent)
    if raw == home:
        return "~"
    if raw.startswith(home + os.sep):
        return "~" + raw[len(home) :]
    return raw


def moved_index(
    selected: int,
    keyval: int,
    rows_per_page: int,
    count: int,
    *,
    two_columns: bool = False,
) -> Optional[int]:
    """Compute the next selection index for arrow and page keys."""
    if count <= 0:
        return None
    last = count - 1
    page = max(1, rows_per_page)
    if keyval == Gdk.KEY_Down:
        return min(last, selected + 1)
    if keyval == Gdk.KEY_Up:
        return max(0, selected - 1)
    if keyval == Gdk.KEY_Page_Down:
        return min(last, selected + page)
    if keyval == Gdk.KEY_Page_Up:
        return max(0, selected - page)
    if two_columns:
        if keyval == Gdk.KEY_Right:
            return selected + page if (selected + page) < count else selected
        if keyval == Gdk.KEY_Left:
            return selected - page if selected >= page else selected
    return None


class Recent:
    """Atomic, sealing-aware JSON history of up to ``MAX_RECENT`` recently opened search items."""

    def __init__(
        self,
        path: Optional[Path] = None,
        items: Optional[list[Found]] = None,
        *,
        locked: bool = False,
    ) -> None:
        self._path = path
        self._items: list[Found] = list(items)[:MAX_RECENT] if items is not None else []
        self._locked = locked
        self._loaded = (path is None) or (not locked)

    @staticmethod
    def _parse_raw(raw: Any) -> list[Found]:
        if not isinstance(raw, list):
            return []
        parsed: list[Found] = []
        seen: set[tuple[TargetKind, str]] = set()
        for entry in raw:
            item = Found.from_dict(entry)
            if item is None:
                continue
            key = (item.target.kind, item.target.value)
            if key in seen:
                continue
            seen.add(key)
            parsed.append(item)
            if len(parsed) >= MAX_RECENT:
                break
        return parsed

    @classmethod
    def load(cls, path: Path) -> Recent:
        try:
            raw = kept.try_load(path, list, expected_type=list)
        except kept.SealedFileError as exc:
            logger.warning("search history is sealed and locked: %s", exc)
            return cls(path=path, items=[], locked=True)
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(path)
                except OSError:
                    pass
            return cls(path=path, items=[], locked=False)
        return cls(path=path, items=cls._parse_raw(raw), locked=False)

    @property
    def is_loaded(self) -> bool:
        return self._loaded and not self._locked

    def list_items(self) -> list[Found]:
        return list(self._items)

    def _save(self) -> None:
        if self._path is None or self._locked:
            return
        use_seal = kept.has_sealer() or kept.is_sealed_file(self._path)
        try:
            kept.save(self._path, [item.to_dict() for item in self._items], seal=use_seal)
        except kept.SealedFileError as exc:
            logger.warning("search history save skipped (keyring locked): %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("search history save failed: %s", exc)

    def add(self, item: Found) -> None:
        if item.target.kind in (TargetKind.WINDOW, TargetKind.ANSWER):
            return
        key = (item.target.kind, item.target.value)
        self._items = [
            existing
            for existing in self._items
            if (existing.target.kind, existing.target.value) != key
        ]
        self._items.insert(0, item)
        self._items = self._items[:MAX_RECENT]
        self._save()

    def forget(self, target: Target) -> None:
        key = (target.kind, target.value)
        before = len(self._items)
        self._items = [
            item
            for item in self._items
            if (item.target.kind, item.target.value) != key
        ]
        if len(self._items) != before:
            self._save()

    def clear(self) -> None:
        if self._items:
            self._items.clear()
            self._save()


# --- Linux discovery & launching helpers ---


def _list_installed_apps() -> list[AppItem]:
    items: list[AppItem] = []
    seen_ids: set[str] = set()
    try:
        all_apps = Gio.AppInfo.get_all()
    except Exception:  # noqa: BLE001
        return items

    for info in all_apps:
        try:
            if not info.should_show():
                continue
            desktop_id = info.get_id() or ""
            name = (info.get_name() or "").strip()
            if not desktop_id or not name or desktop_id in seen_ids:
                continue
            seen_ids.add(desktop_id)
            exe = info.get_executable() or ""
            generic_name = ""
            keywords = ""
            if isinstance(info, Gio.DesktopAppInfo):
                generic_name = info.get_generic_name() or ""
                kw_list = info.get_keywords() or []
                keywords = " ".join(str(k) for k in kw_list)
            gicon = info.get_icon()
            icon_str = gicon.to_string() if gicon is not None else None
            items.append(
                AppItem(
                    name=name,
                    desktop_id=desktop_id,
                    exe=Path(exe).name if exe else "",
                    generic_name=generic_name,
                    keywords=keywords,
                    icon_str=icon_str,
                )
            )
        except Exception:  # noqa: BLE001
            continue

    items.sort(key=lambda a: a.name.lower())
    return items


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _list_open_windows() -> list[WindowItem]:
    """List open non-Pillqube X11 windows via ``wmctrl`` (single call) or ``xdotool``."""
    my_pid = str(os.getpid())
    env = _cmd_env()
    windows: list[WindowItem] = []

    if shutil.which("wmctrl"):
        try:
            proc = subprocess.run(
                ["wmctrl", "-lpx"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.0,
                env=env,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split(None, 5)
                    if len(parts) < 5:
                        continue
                    wid, desk, pid, wm_class = parts[0], parts[1], parts[2], parts[3]
                    title = parts[5].strip() if len(parts) >= 6 else ""
                    if pid == my_pid or not _WID_RE.fullmatch(wid):
                        continue
                    cls_low = wm_class.lower()
                    # Skip Cinnamon's desktop icon background layer and sticky shell panels.
                    if cls_low.startswith("desktop_window"):
                        continue
                    if desk == "-1" and cls_low.startswith(("cinnamon", "nemo-desktop", "mate-panel", "xfce4-panel")):
                        continue
                    windows.append(
                        WindowItem(wid=wid, title=title, wm_class=wm_class, pid=pid)
                    )
                return windows
        except (subprocess.SubprocessError, OSError):
            pass

    if shutil.which("xdotool"):
        try:
            proc = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--class", "."],
                capture_output=True,
                text=True,
                timeout=0.8,
                env=env,
                check=False,
            )
            if proc.returncode == 0:
                for raw_wid in proc.stdout.splitlines()[:20]:
                    wid = raw_wid.strip()
                    if not _WID_RE.fullmatch(wid):
                        continue
                    pid_p = subprocess.run(
                        ["xdotool", "getwindowpid", wid],
                        capture_output=True,
                        text=True,
                        timeout=0.4,
                        env=env,
                        check=False,
                    )
                    pid = pid_p.stdout.strip() if pid_p.returncode == 0 else ""
                    if pid == my_pid:
                        continue
                    cls_p = subprocess.run(
                        ["xdotool", "getwindowclassname", wid],
                        capture_output=True,
                        text=True,
                        timeout=0.4,
                        env=env,
                        check=False,
                    )
                    wm_class = cls_p.stdout.strip() if cls_p.returncode == 0 else ""
                    if wm_class.lower().startswith("desktop_window"):
                        continue
                    name_p = subprocess.run(
                        ["xdotool", "getwindowname", wid],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=0.4,
                        env=env,
                        check=False,
                    )
                    title = name_p.stdout.strip() if name_p.returncode == 0 else ""
                    if wm_class or title:
                        windows.append(
                            WindowItem(wid=wid, title=title, wm_class=wm_class, pid=pid)
                        )
        except (subprocess.SubprocessError, OSError):
            pass

    return windows


def _windows_matching_app(app: AppItem, windows: list[WindowItem]) -> list[WindowItem]:
    if not windows:
        return []
    keys: set[str] = set()
    stem = (
        app.desktop_id[:-8].lower()
        if app.desktop_id.lower().endswith(".desktop")
        else app.desktop_id.lower()
    )
    if len(stem) >= 3:
        keys.add(stem)
        tail = stem.rsplit(".", 1)[-1]
        if len(tail) >= 3:
            keys.add(tail)
    if app.exe:
        exe_low = Path(app.exe).name.lower()
        if len(exe_low) >= 3 and exe_low not in _GENERIC_EXES:
            keys.add(exe_low)
    name_low = app.name.strip().lower()
    if len(name_low) >= 3:
        keys.add(name_low)

    matched: list[WindowItem] = []
    for win in windows:
        cls_low = win.wm_class.lower()
        cls_tokens = {t for t in _WORD_SPLIT_RE.split(cls_low) if len(t) >= 3}
        if any(
            k in cls_tokens or (len(k) >= 4 and k in cls_low)
            for k in keys
        ):
            matched.append(win)
    return matched


def _activate_window(wid: str) -> bool:
    if not _WID_RE.fullmatch(wid):
        return False
    if shutil.which("wmctrl"):
        try:
            proc = subprocess.run(
                ["wmctrl", "-ia", wid],
                capture_output=True,
                timeout=0.8,
                env=_cmd_env(),
                check=False,
            )
            if proc.returncode == 0:
                return True
        except (subprocess.SubprocessError, OSError):
            pass
    if shutil.which("xdotool"):
        try:
            proc = subprocess.run(
                ["xdotool", "windowactivate", wid],
                capture_output=True,
                timeout=0.8,
                env=_cmd_env(),
                check=False,
            )
            if proc.returncode == 0:
                return True
        except (subprocess.SubprocessError, OSError):
            pass
    return False


def _prefers_new_window(app: AppItem, new_window_list: list[str]) -> bool:
    if not new_window_list:
        return False
    hay = f"{app.desktop_id} {app.exe} {app.name}".lower()
    return any(entry.strip().lower() in hay for entry in new_window_list if entry.strip())


def _search_user_files(query: str, cancel_event: threading.Event) -> list[str]:
    """Bounded live scan across standard user folders, cancellable on new typing."""
    q = query.strip().lower()
    if len(q) < 2:
        return []
    tokens = q.split()
    match_full = os.sep in q
    home = Path.home()
    roots = [
        home / sub
        for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")
        if (home / sub).is_dir()
    ]

    deadline = time.monotonic() + SCAN_TIME_LIMIT_S
    visited = 0
    scored: list[tuple[int, str]] = []

    def _check_entry(entry_name: str, full_path: str) -> None:
        target = full_path.lower() if match_full else entry_name.lower()
        if not all(tok in target for tok in tokens):
            return
        sc = score_match(entry_name, q)
        scored.append((sc if sc is not None else 250, full_path))

    # Top-level non-hidden entries directly inside ~
    try:
        with os.scandir(home) as it:
            for entry in it:
                if cancel_event.is_set():
                    return []
                if entry.name.startswith("."):
                    continue
                if entry.is_file(follow_symlinks=False):
                    _check_entry(entry.name, entry.path)
    except OSError:
        pass

    for root in roots:
        if cancel_event.is_set() or time.monotonic() >= deadline or visited >= MAX_SCAN_ENTRIES:
            break
        root_depth = len(root.parts)
        for cur_dir, subdirs, files in os.walk(root, followlinks=False):
            if cancel_event.is_set() or time.monotonic() >= deadline or visited >= MAX_SCAN_ENTRIES:
                break
            cur_path = Path(cur_dir)
            if len(cur_path.parts) - root_depth >= MAX_SCAN_DEPTH:
                subdirs[:] = []
            else:
                subdirs[:] = [
                    d
                    for d in subdirs
                    if not d.startswith(".") and d not in _SKIP_DIRS
                ]
            for dname in subdirs:
                if visited >= MAX_SCAN_ENTRIES:
                    break
                visited += 1
                _check_entry(dname, os.path.join(cur_dir, dname))
            for fname in files:
                if visited >= MAX_SCAN_ENTRIES:
                    break
                if fname.startswith("."):
                    continue
                visited += 1
                _check_entry(fname, os.path.join(cur_dir, fname))

    scored.sort(key=lambda pair: (-pair[0], pair[1].lower()))
    return [path for _sc, path in scored[:MAX_FILES_SHOWN]]


def _open_settings_page(cinnamon_mod: str, gnome_panel: str) -> bool:
    if shutil.which("cinnamon-settings"):
        cmd = ["cinnamon-settings"] + ([cinnamon_mod] if cinnamon_mod else [])
    elif shutil.which("gnome-control-center"):
        cmd = ["gnome-control-center"] + ([gnome_panel] if gnome_panel else [])
    elif shutil.which("xfce4-settings-manager"):
        cmd = ["xfce4-settings-manager"]
    else:
        return False
    try:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError as exc:
        logger.debug("could not open settings %s: %s", cmd, exc)
        return False


def _reveal_in_file_manager(path: str) -> None:
    if not os.path.isabs(path) or "\x00" in path:
        return
    try:
        file_uri = Path(path).as_uri()
    except ValueError:
        return
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
            | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1",
            None,
        )
        proxy.call_sync(
            "ShowItems",
            GLib.Variant("(ass)", ([file_uri], "")),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return
    except GLib.Error:
        pass
    folder = Path(path) if os.path.isdir(path) else Path(path).parent
    try:
        Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not open folder for %s: %s", path, exc)


def _icon_for_found(item: Found) -> Gtk.Image:
    if item.icon_str:
        try:
            gicon = Gio.Icon.new_for_string(item.icon_str)
            img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.MENU)
            img.set_pixel_size(ICON_PX)
            return img
        except GLib.Error:
            pass

    if item.target.kind is TargetKind.FILE:
        if os.path.isdir(item.target.value):
            img = Gtk.Image.new_from_icon_name("folder-symbolic", Gtk.IconSize.MENU)
            img.set_pixel_size(ICON_PX)
            return img
        try:
            ctype, _uncertain = Gio.content_type_guess(item.target.value, None)
            if ctype:
                img = Gtk.Image.new_from_gicon(
                    Gio.content_type_get_icon(ctype), Gtk.IconSize.MENU
                )
                img.set_pixel_size(ICON_PX)
                return img
        except Exception:  # noqa: BLE001
            pass

    fallback_name = {
        TargetKind.APP: "application-x-executable-symbolic",
        TargetKind.WINDOW: "window-new-symbolic",
        TargetKind.FILE: "text-x-generic-symbolic",
        TargetKind.PAGE: "preferences-system-symbolic",
        TargetKind.ANSWER: "accessories-calculator-symbolic",
        TargetKind.WEB: "web-browser-symbolic",
    }[item.target.kind]
    img = Gtk.Image.new_from_icon_name(fallback_name, Gtk.IconSize.MENU)
    img.set_pixel_size(16)
    return img


# --- Search Panel ---


class SearchPanel(BasePanel):
    """GTK 3 Search tab for apps, open windows, settings, local files, math, and web."""

    panel_id = PanelId.SEARCH

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._only: Optional[Only] = None
        self._apps: list[AppItem] = []
        self._apps_by_id: dict[str, AppItem] = {}
        self._windows: list[WindowItem] = []
        self._files: list[str] = []
        self._found: list[Found] = []
        self._recent: Recent = Recent.load(DATA_DIR / RECENT_FILENAME)

        self._selected: int = 0
        self._web_meant: bool = False
        self._failed: bool = False
        self._entry_focused: bool = False
        self._clearing: bool = False
        self._new_window_apps: list[str] = []
        self._stopped: bool = False

        # Background scan state
        self._ask_id: int = 0
        self._debounce_timer: Optional[int] = None
        self._file_cancel: Optional[threading.Event] = None
        self._open_gen: int = 0

        # Row widget references for flicker-free selection updates
        self._row_widgets: list[Gtk.Widget] = []
        self._row_detail_labels: list[Optional[Gtk.Label]] = []
        self._row_action_btns: list[Optional[Gtk.Button]] = []
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

        self._sync_cfg()

    def _sync_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is not None:
            self._new_window_apps = list(cfg.search.new_window)

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    # --- Public helpers (matches panel.rs API for hotkeys or future launcher) ---

    def focus_search(self) -> None:
        if self._widget is not None:
            self._entry.grab_focus()

    def set_only(self, only: Optional[Only]) -> None:
        self._only = only
        if self._widget is not None:
            self._sync_only_chip()
            self._refresh_found()

    def clear_typed(self) -> None:
        if self._widget is not None:
            self._entry.set_text("")
        self._trigger_search()

    # --- CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        bar_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        bar_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x20)
        sel_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        hover_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        lum = 0.299 * theme.accent.r + 0.587 * theme.accent.g + 0.114 * theme.accent.b
        chip_ink = Rgba(0x12, 0x14, 0x18, 0xFF) if lum > 140.0 else Rgba(0xFF, 0xFF, 0xFF, 0xFF)

        css = f"""
        .pq-srch-bar {{
            background-color: {bar_bg.to_css()};
            border-radius: 17px;
            padding: 2px 12px 2px 10px;
            min-height: 34px;
        }}
        .pq-srch-bar-active {{
            background-color: {bar_active.to_css()};
        }}
        .pq-srch-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 13.5px;
            padding: 0;
        }}
        .pq-srch-only-chip {{
            background-color: {theme.accent.to_css()};
            color: {chip_ink.to_css()};
            border-radius: 10px;
            padding: 1px 8px;
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-srch-head {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-weight: 600;
        }}
        .pq-srch-clear {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            padding: 1px 8px;
            font-size: 11.5px;
            font-weight: 600;
        }}
        .pq-srch-clear:hover {{
            background-color: {hover_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-srch-row {{
            border-radius: 9px;
            padding: 3px 8px;
            min-height: 28px;
        }}
        .pq-srch-row:hover {{
            background-color: {hover_bg.to_css()};
        }}
        .pq-srch-row-sel {{
            background-color: {sel_bg.to_css()};
        }}
        .pq-srch-name {{
            color: {theme.text.to_css()};
            font-size: 13px;
        }}
        .pq-srch-row-sel .pq-srch-name {{
            font-weight: 600;
        }}
        .pq-srch-answer {{
            color: {theme.text.to_css()};
            font-size: 17px;
            font-weight: 700;
        }}
        .pq-srch-detail {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-srch-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-srch-icon-btn:hover {{
            background-color: {sel_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-srch-hint {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        .pq-srch-hint-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("search CSS update failed: %s", exc)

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

        # Search input pill
        self._bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._bar.get_style_context().add_class("pq-srch-bar")
        search_icon = Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU)
        search_icon.set_pixel_size(14)

        self._only_chip = Gtk.Label()
        self._only_chip.get_style_context().add_class("pq-srch-only-chip")
        self._only_chip.set_no_show_all(True)

        self._entry = Gtk.Entry()
        self._entry.set_has_frame(False)
        self._entry.set_hexpand(True)
        self._entry.set_max_length(MOST_TYPED_CHARS)
        self._entry.set_placeholder_text("Search")
        self._entry.get_style_context().add_class("pq-srch-entry")
        self._entry.connect("changed", self._on_entry_changed)
        self._entry.connect("focus-in-event", self._on_entry_focus_in)
        self._entry.connect("focus-out-event", self._on_entry_focus_out)
        self._entry.connect("key-press-event", self._on_entry_key_press)

        self._bar.pack_start(search_icon, False, False, 0)
        self._bar.pack_start(self._only_chip, False, False, 0)
        self._bar.pack_start(self._entry, True, True, 0)

        # Body stack: recent / results / hint
        self._body_stack = Gtk.Stack()
        self._body_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._body_stack.set_vexpand(True)

        # 1. Recent 2-column page
        recent_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        recent_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        r_lbl = Gtk.Label(label="Recent")
        r_lbl.get_style_context().add_class("pq-srch-head")
        r_lbl.set_xalign(0.0)
        r_lbl.set_margin_start(6)
        clear_btn = Gtk.Button(label="Clear")
        clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        clear_btn.set_focus_on_click(False)
        clear_btn.get_style_context().add_class("pq-srch-clear")
        clear_btn.connect("clicked", self._on_clear_recent)
        recent_head.pack_start(r_lbl, True, True, 0)
        recent_head.pack_end(clear_btn, False, False, 0)

        self._recent_grid = Gtk.Grid()
        self._recent_grid.set_column_homogeneous(True)
        self._recent_grid.set_column_spacing(12)
        self._recent_grid.set_row_spacing(2)
        self._recent_grid.set_vexpand(True)
        recent_page.pack_start(recent_head, False, False, 0)
        recent_page.pack_start(self._recent_grid, True, True, 0)
        self._body_stack.add_named(recent_page, "recent")

        # 2. Search results list
        self._results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._results_scroll = Gtk.ScrolledWindow()
        self._results_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._results_scroll.set_overlay_scrolling(True)
        self._results_scroll.add(self._results_box)
        self._body_stack.add_named(self._results_scroll, "results")

        # 3. Empty / hint page
        hint_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hint_box.set_valign(Gtk.Align.CENTER)
        hint_box.set_halign(Gtk.Align.CENTER)
        hint_title = Gtk.Label(label="Apps, system settings and your files, by name")
        hint_title.get_style_context().add_class("pq-srch-hint")
        hint_sub = Gtk.Label(label="Enter opens  ·  Ctrl+Enter shows the folder  ·  Esc closes")
        hint_sub.get_style_context().add_class("pq-srch-hint-sub")
        hint_box.pack_start(hint_title, False, False, 0)
        hint_box.pack_start(hint_sub, False, False, 0)
        self._body_stack.add_named(hint_box, "hint")

        root.pack_start(self._bar, False, False, 0)
        root.pack_start(self._body_stack, True, True, 0)

        self._apply_css()
        root.show_all()
        self._sync_only_chip()
        self._refresh_found()
        return root

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._open_gen += 1
        gen = self._open_gen
        self._sync_cfg()
        self._theme_sig = None
        self._apply_css()
        if not self._recent.is_loaded:
            self._recent = Recent.load(DATA_DIR / RECENT_FILENAME)

        # Refresh installed apps and open windows asynchronously off the UI thread.
        run_background(_list_installed_apps, lambda res, err, g=gen: self._on_apps_loaded(g, res, err))
        run_background(_list_open_windows, lambda res, err, g=gen: self._on_windows_loaded(g, res, err))
        self._refresh_found()

    def on_close(self) -> None:
        super().on_close()
        self._open_gen += 1
        self._ask_id += 1
        self._cancel_pending_file_scan()
        self._release_focus()
        if self._widget is not None:
            self._clearing = True
            try:
                self._entry.set_text("")
            finally:
                self._clearing = False
        self._only = None
        self._files.clear()
        self._windows.clear()
        self._found.clear()
        self._selected = 0
        self._web_meant = False
        self._failed = False
        self._sync_only_chip()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_cfg()
            self._theme_sig = None
            self._apply_css()

    def holds_open(self) -> bool:
        return self._entry_focused or (
            self._widget is not None and self._entry.has_focus()
        )

    def shutdown(self) -> None:
        self._stopped = True
        self._open_gen += 1
        self._cancel_pending_file_scan()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Async results ---

    def _on_apps_loaded(self, gen: int, result: Any, err: Optional[Exception]) -> None:
        if self._stopped or gen != self._open_gen or err is not None:
            return
        apps = list(result)
        self._apps = apps
        self._apps_by_id = {a.desktop_id: a for a in apps}
        if self._is_open and not self._shows_recent():
            self._refresh_found()

    def _on_windows_loaded(self, gen: int, result: Any, err: Optional[Exception]) -> None:
        if self._stopped or gen != self._open_gen or err is not None:
            return
        self._windows = list(result)
        if self._is_open and not self._shows_recent():
            self._refresh_found()

    # --- Querying & ranking ---

    def _query(self) -> str:
        return self._entry.get_text() if self._widget is not None else ""

    def _shows_recent(self) -> bool:
        return not self._query().strip()

    def _waits_for_word(self) -> bool:
        if self._web_meant or not (0 <= self._selected < len(self._found)):
            return False
        return self._found[self._selected].target.kind is TargetKind.WEB

    def _cancel_pending_file_scan(self) -> None:
        if self._debounce_timer is not None:
            GLib.source_remove(self._debounce_timer)
            self._debounce_timer = None
        if self._file_cancel is not None:
            self._file_cancel.set()
            self._file_cancel = None

    def _trigger_search(self) -> None:
        self._ask_id += 1
        ask_id = self._ask_id
        self._cancel_pending_file_scan()
        self._web_meant = False
        self._failed = False

        query = self._query().strip()
        if not query:
            self._files.clear()
            self._selected = 0
            self._refresh_found()
            return

        # Keep previous file matches that still fit while the new scan runs.
        q_low = query.lower()
        q_tokens = q_low.split()
        match_full = os.sep in q_low
        self._files = [
            p
            for p in self._files
            if all(tok in (p.lower() if match_full else Path(p).name.lower()) for tok in q_tokens)
        ]
        self._refresh_found()

        if len(query) >= 2 and self._only in (None, Only.FILES):
            self._debounce_timer = GLib.timeout_add(
                FILE_DEBOUNCE_MS,
                lambda aid=ask_id, q=query: self._start_file_scan(aid, q),
            )

    def _start_file_scan(self, ask_id: int, query: str) -> bool:
        self._debounce_timer = None
        if self._stopped or not self._is_open or ask_id != self._ask_id:
            return False
        cancel = threading.Event()
        self._file_cancel = cancel

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or not self._is_open or ask_id != self._ask_id or err is not None:
                return
            self._files = list(result)
            self._refresh_found()

        run_background(lambda q=query, c=cancel: _search_user_files(q, c), _done)
        return False

    def _compute_results(self) -> list[Found]:
        query = self._query().strip()
        if not query:
            recent = self._recent.list_items()
            if self._only is not None:
                recent = [it for it in recent if self._only.fits(it.target)]
            return recent

        out: list[Found] = []

        # 1. Safe calculator result at the very top when unrestricted
        if self._only is None:
            ans = eval_math(query)
            if ans is not None:
                out.append(
                    Found(
                        name=f"= {ans}",
                        detail="Enter to copy",
                        target=Target(TargetKind.ANSWER, ans),
                    )
                )

        # 2. Applications (plus matching open windows indented directly below)
        if self._only in (None, Only.APPS):
            scored_apps: list[tuple[int, AppItem]] = []
            for app in self._apps:
                extra = f"{app.generic_name} {app.keywords} {app.exe}"
                sc = score_match(app.name, query, extra)
                if sc is not None:
                    scored_apps.append((sc, app))
            scored_apps.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
            for _sc, app in scored_apps[:MAX_APPS_SHOWN]:
                open_wins = _windows_matching_app(app, self._windows)
                out.append(
                    Found(
                        name=app.name,
                        detail="Running" if open_wins else (app.generic_name or "App"),
                        target=Target(TargetKind.APP, app.desktop_id),
                        icon_str=app.icon_str,
                        app_id=app.desktop_id,
                    )
                )
                for win in open_wins[:MAX_WINDOWS_PER_APP]:
                    out.append(
                        Found(
                            name=win.title or app.name,
                            detail="Window",
                            target=Target(TargetKind.WINDOW, win.wid, extra=app.desktop_id),
                            icon_str=app.icon_str,
                            app_id=app.desktop_id,
                        )
                    )

        # 3. Desktop settings pages
        if self._only in (None, Only.SETTINGS):
            scored_pages: list[tuple[int, tuple[str, str, str, str]]] = []
            for page in _SETTINGS_PAGES:
                sc = score_match(page[0], query, page[1])
                if sc is not None:
                    scored_pages.append((sc, page))
            scored_pages.sort(key=lambda pair: (-pair[0], pair[1][0].lower()))
            for _sc, (name, _kw, cinn, gnome) in scored_pages[:MAX_PAGES_SHOWN]:
                out.append(
                    Found(
                        name=name,
                        detail="Settings",
                        target=Target(TargetKind.PAGE, cinn, extra=gnome),
                    )
                )

        # 4. Local files
        if self._only in (None, Only.FILES):
            for path_str in self._files[:MAX_FILES_SHOWN]:
                out.append(
                    Found(
                        name=Path(path_str).name or path_str,
                        detail=_short_parent_dir(path_str),
                        target=Target(TargetKind.FILE, path_str),
                    )
                )

        # 5. Web search fallback (only when unrestricted)
        if self._only is None:
            out.append(
                Found(
                    name=f'Search web for "{query}"',
                    detail="Press Enter again to search online",
                    target=Target(TargetKind.WEB, query),
                )
            )
        return out

    def _refresh_found(self) -> None:
        if self._widget is None:
            return
        prev_target = (
            self._found[self._selected].target
            if (0 < self._selected < len(self._found))
            else None
        )
        self._found = self._compute_results()
        if prev_target is not None:
            self._selected = next(
                (i for i, f in enumerate(self._found) if f.target == prev_target),
                0,
            )
        else:
            self._selected = 0
        self._rebuild_body()

    # --- UI building & in-place selection updates ---

    def _sync_only_chip(self) -> None:
        if self._widget is None:
            return
        if self._only is not None:
            self._only_chip.set_text(self._only.label)
            self._only_chip.show()
        else:
            self._only_chip.hide()

    def _rebuild_body(self) -> None:
        self._row_widgets.clear()
        self._row_detail_labels.clear()
        self._row_action_btns.clear()

        if self._shows_recent():
            if not self._found:
                _clear_children(self._recent_grid)
                self._body_stack.set_visible_child_name("hint")
                return
            _clear_children(self._recent_grid)
            count = min(len(self._found), MAX_RECENT)
            rows = max(1, math.ceil(count / float(RECENT_COLS)))
            for idx in range(count):
                item = self._found[idx]
                row_w = self._build_recent_row(idx, item)
                self._row_widgets.append(row_w)
                self._row_detail_labels.append(None)
                self._row_action_btns.append(None)
                self._recent_grid.attach(row_w, idx // rows, idx % rows, 1, 1)
            self._recent_grid.show_all()
            self._body_stack.set_visible_child_name("recent")
            self._sync_selection_styles()
            return

        if not self._found:
            _clear_children(self._results_box)
            self._body_stack.set_visible_child_name("hint")
            return

        _clear_children(self._results_box)
        for idx, item in enumerate(self._found):
            row_w, detail_lbl, action_btn = self._build_result_row(idx, item)
            self._row_widgets.append(row_w)
            self._row_detail_labels.append(detail_lbl)
            self._row_action_btns.append(action_btn)
            self._results_box.pack_start(row_w, False, False, 0)
        self._results_box.show_all()
        self._body_stack.set_visible_child_name("results")
        self._sync_selection_styles()

    def _build_recent_row(self, index: int, item: Found) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        box.get_style_context().add_class("pq-srch-row")

        open_btn = Gtk.Button()
        open_btn.set_relief(Gtk.ReliefStyle.NONE)
        open_btn.set_focus_on_click(False)
        open_btn.set_hexpand(True)
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        inner.pack_start(_icon_for_found(item), False, False, 0)
        lbl = Gtk.Label(label=item.name)
        lbl.get_style_context().add_class("pq-srch-name")
        lbl.set_xalign(0.0)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        inner.pack_start(lbl, True, True, 0)
        open_btn.add(inner)
        open_btn.connect("clicked", lambda _b, i=index: self._run(i, show=False))

        rm_btn = Gtk.Button()
        rm_btn.set_relief(Gtk.ReliefStyle.NONE)
        rm_btn.set_focus_on_click(False)
        rm_btn.get_style_context().add_class("pq-srch-icon-btn")
        rm_btn.set_tooltip_text("Remove from recent")
        rm_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        rm_icon.set_pixel_size(11)
        rm_btn.set_image(rm_icon)
        rm_btn.connect("clicked", lambda _b, i=index: self._forget_recent(i))

        box.pack_start(open_btn, True, True, 0)
        box.pack_end(rm_btn, False, False, 0)
        return box

    def _build_result_row(
        self,
        index: int,
        item: Found,
    ) -> tuple[Gtk.Widget, Gtk.Label, Optional[Gtk.Button]]:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.get_style_context().add_class("pq-srch-row")
        if item.target.kind is TargetKind.WINDOW:
            box.set_margin_start(22)

        open_btn = Gtk.Button()
        open_btn.set_relief(Gtk.ReliefStyle.NONE)
        open_btn.set_focus_on_click(False)
        open_btn.set_hexpand(True)
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        inner.pack_start(_icon_for_found(item), False, False, 0)

        name_lbl = Gtk.Label(label=item.name)
        name_lbl.get_style_context().add_class(
            "pq-srch-answer" if item.target.kind is TargetKind.ANSWER else "pq-srch-name"
        )
        name_lbl.set_xalign(0.0)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        inner.pack_start(name_lbl, True, True, 0)

        detail_lbl = Gtk.Label(label=item.detail)
        detail_lbl.get_style_context().add_class("pq-srch-detail")
        detail_lbl.set_xalign(1.0)
        detail_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        detail_lbl.set_max_width_chars(24)
        inner.pack_end(detail_lbl, False, False, 0)

        open_btn.add(inner)
        open_btn.connect("clicked", lambda _b, i=index: self._run(i, show=False))
        box.pack_start(open_btn, True, True, 0)

        action_btn: Optional[Gtk.Button] = None
        if item.target.kind is TargetKind.FILE:
            action_btn = Gtk.Button()
            action_btn.set_relief(Gtk.ReliefStyle.NONE)
            action_btn.set_focus_on_click(False)
            action_btn.get_style_context().add_class("pq-srch-icon-btn")
            action_btn.set_tooltip_text("Show in folder")
            f_icon = Gtk.Image.new_from_icon_name("folder-open-symbolic", Gtk.IconSize.MENU)
            f_icon.set_pixel_size(12)
            action_btn.set_image(f_icon)
            action_btn.connect("clicked", lambda _b, i=index: self._run(i, show=True))
            box.pack_end(action_btn, False, False, 0)
        elif item.target.kind is TargetKind.APP and item.detail == "Running":
            action_btn = Gtk.Button()
            action_btn.set_relief(Gtk.ReliefStyle.NONE)
            action_btn.set_focus_on_click(False)
            action_btn.get_style_context().add_class("pq-srch-icon-btn")
            action_btn.set_tooltip_text("Open new window")
            p_icon = Gtk.Image.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
            p_icon.set_pixel_size(12)
            action_btn.set_image(p_icon)
            action_btn.connect("clicked", lambda _b, i=index: self._run(i, show=True))
            box.pack_end(action_btn, False, False, 0)

        return (box, detail_lbl, action_btn)

    def _sync_selection_styles(self) -> None:
        waits = self._waits_for_word()
        for idx, row_w in enumerate(self._row_widgets):
            ctx = row_w.get_style_context()
            is_sel = (idx == self._selected) and not waits
            if is_sel:
                ctx.add_class("pq-srch-row-sel")
            else:
                ctx.remove_class("pq-srch-row-sel")

            detail_lbl = self._row_detail_labels[idx]
            if detail_lbl is not None and idx < len(self._found):
                item = self._found[idx]
                if idx == self._selected and self._failed:
                    detail_lbl.set_text("Couldn't be opened")
                elif item.target.kind is TargetKind.WEB:
                    detail_lbl.set_text(
                        "Browser" if self._web_meant else "Press Enter again to search online"
                    )
                else:
                    detail_lbl.set_text(item.detail)

        self._schedule_scroll_into_view()

    def _schedule_scroll_into_view(self) -> None:
        if self._shows_recent() or not (0 <= self._selected < len(self._row_widgets)):
            return
        idx = self._selected

        def _scroll() -> bool:
            if not self._is_open or self._shows_recent() or idx >= len(self._row_widgets):
                return False
            row_w = self._row_widgets[idx]
            adj = self._results_scroll.get_vadjustment()
            if adj is None:
                return False
            coords = row_w.translate_coordinates(self._results_box, 0, 0)
            if coords is None:
                return False
            _rx, ry = coords
            rh = row_w.get_allocated_height()
            if rh > 0:
                adj.clamp_page(float(ry), float(ry + rh))
            return False

        GLib.idle_add(_scroll)

    # --- Execution ---

    def _release_focus(self) -> None:
        self._entry_focused = False
        if self._widget is None:
            return
        self._bar.get_style_context().remove_class("pq-srch-bar-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._entry.has_focus():
            toplevel.set_focus(None)

    def _enter(self, *, show: bool) -> None:
        if self._waits_for_word():
            self._web_meant = True
            self._sync_selection_styles()
            return
        self._run(self._selected, show=show)

    def _record_recent(self, chosen: Found) -> None:
        if chosen.target.kind is TargetKind.WINDOW:
            parent_app = self._apps_by_id.get(chosen.target.extra)
            if parent_app is not None:
                self._recent.add(
                    Found(
                        name=parent_app.name,
                        detail=parent_app.generic_name or "App",
                        target=Target(TargetKind.APP, parent_app.desktop_id),
                        icon_str=parent_app.icon_str,
                        app_id=parent_app.desktop_id,
                    )
                )
        else:
            self._recent.add(chosen)

    def _finish_open(self, chosen: Found, *, gen: Optional[int] = None) -> None:
        self._record_recent(chosen)
        if gen is not None and gen != self._open_gen:
            return
        self._failed = False
        self._release_focus()
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _launch_desktop_app(self, desktop_id: str) -> bool:
        try:
            info = Gio.DesktopAppInfo.new(desktop_id)
            if info is None:
                return False
            return bool(info.launch([], None))
        except (TypeError, GLib.Error) as exc:
            logger.debug("app launch failed for %s: %s", desktop_id, exc)
            return False

    def _run(self, index: int, *, show: bool) -> None:
        if not (0 <= index < len(self._found)):
            return
        self._selected = index
        item = self._found[index]
        target = item.target
        gen = self._open_gen

        if target.kind is TargetKind.ANSWER:
            clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            if clip is not None:
                clip.set_text(target.value, -1)
                clip.store()
                self._failed = False
                self._release_focus()
                if hasattr(self.app, "collapse"):
                    self.app.collapse()
            else:
                self._failed = True
                self._sync_selection_styles()
            return

        if target.kind is TargetKind.WEB:
            url = WEB_SEARCH_URL + urllib.parse.quote(target.value, safe="")
            try:
                Gio.AppInfo.launch_default_for_uri(url, None)
                self._finish_open(item)
            except GLib.Error:
                self._failed = True
                self._sync_selection_styles()
            return

        if target.kind is TargetKind.PAGE:
            ok = _open_settings_page(target.value, target.extra)
            if ok:
                self._finish_open(item)
            else:
                self._failed = True
                self._sync_selection_styles()
            return

        if target.kind is TargetKind.FILE:
            if not os.path.exists(target.value):
                self._failed = True
                self._sync_selection_styles()
                return
            if show:
                path_val = target.value
                run_background(lambda p=path_val: _reveal_in_file_manager(p))
                self._finish_open(item)
                return
            try:
                uri = Path(target.value).as_uri()
                Gio.AppInfo.launch_default_for_uri(uri, None)
                self._finish_open(item)
            except (ValueError, GLib.Error):
                self._failed = True
                self._sync_selection_styles()
            return

        if target.kind is TargetKind.WINDOW:
            wid = target.value

            def _done(ok: Any, _err: Optional[Exception]) -> None:
                if self._stopped or gen != self._open_gen:
                    return
                if ok:
                    self._finish_open(item, gen=gen)
                else:
                    self._failed = True
                    self._sync_selection_styles()

            run_background(lambda w=wid: _activate_window(w), _done)
            return

        # TargetKind.APP
        desktop_id = target.value
        app_obj = self._apps_by_id.get(desktop_id)
        force_new = show or (
            app_obj is not None and _prefers_new_window(app_obj, self._new_window_apps)
        )
        matching_wins = (
            _windows_matching_app(app_obj, self._windows)
            if (app_obj is not None and not force_new)
            else []
        )
        if matching_wins:
            wid = matching_wins[0].wid

            def _after_activate(ok: Any, _err: Optional[Exception]) -> None:
                if self._stopped or gen != self._open_gen:
                    return
                if ok:
                    self._finish_open(item, gen=gen)
                elif self._launch_desktop_app(desktop_id):
                    self._finish_open(item, gen=gen)
                else:
                    self._failed = True
                    self._sync_selection_styles()

            run_background(lambda w=wid: _activate_window(w), _after_activate)
            return

        if self._launch_desktop_app(desktop_id):
            self._finish_open(item)
        else:
            self._failed = True
            self._sync_selection_styles()

    def _forget_recent(self, index: int) -> None:
        if 0 <= index < len(self._found):
            self._recent.forget(self._found[index].target)
            self._refresh_found()

    # --- Widget callbacks ---

    def _on_clear_recent(self, _button: Gtk.Button) -> None:
        self._recent.clear()
        self._refresh_found()

    def _on_entry_changed(self, _entry: Gtk.Entry) -> None:
        if self._clearing:
            return
        self._trigger_search()

    def _on_entry_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = True
        self._bar.get_style_context().add_class("pq-srch-bar-active")
        return False

    def _on_entry_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = False
        self._bar.get_style_context().remove_class("pq-srch-bar-active")
        return False

    def _on_entry_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        keyval = event.keyval
        if keyval == Gdk.KEY_Escape:
            if self._entry.get_text():
                self._entry.set_text("")
            else:
                self._release_focus()
                if hasattr(self.app, "collapse"):
                    self.app.collapse()
            return True

        if keyval == Gdk.KEY_BackSpace and not self._entry.get_text() and self._only is not None:
            self.set_only(None)
            return True

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            show = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
            self._enter(show=show)
            return True

        two_cols = self._shows_recent()
        rows_per_col = (
            max(1, math.ceil(min(len(self._found), MAX_RECENT) / float(RECENT_COLS)))
            if two_cols
            else 5
        )
        nxt = moved_index(
            self._selected,
            keyval,
            rows_per_col,
            len(self._found),
            two_columns=two_cols,
        )
        if nxt is not None:
            self._selected = nxt
            self._web_meant = True
            self._failed = False
            self._sync_selection_styles()
            return True
        return False
