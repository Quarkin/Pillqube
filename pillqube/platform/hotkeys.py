"""Global X11 keyboard shortcuts via Keybinder 3.0 (gir1.2-keybinder-3.0)."""

from __future__ import annotations

import logging
import os
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib

try:
    gi.require_version("Keybinder", "3.0")
    from gi.repository import Keybinder

    _HAS_KEYBINDER = True
except (ImportError, ValueError):
    Keybinder = None  # type: ignore[assignment]
    _HAS_KEYBINDER = False

logger = logging.getLogger(__name__)

_MODIFIER_MAP: dict[str, str] = {
    "ctrl": "<Control>",
    "control": "<Control>",
    "alt": "<Alt>",
    "shift": "<Shift>",
    "super": "<Super>",
    "meta": "<Meta>",
    "win": "<Super>",
}

_KEY_MAP: dict[str, str] = {
    "space": "space",
    "printscreen": "Print",
    "print": "Print",
    "prtsc": "Print",
    "prtscn": "Print",
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "pgup": "Page_Up",
    "pagedown": "Page_Down",
    "pgdn": "Page_Down",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "plus": "plus",
    "minus": "minus",
}


def normalize_accelerator(raw: str) -> Optional[str]:
    """Convert user-friendly hotkey text (e.g. ``Ctrl+PrintScreen``) to GTK format."""
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("off", "none", "disabled"):
        return None

    # Already formatted as a GTK accelerator string.
    if "<" in cleaned and ">" in cleaned:
        return cleaned

    parts = [p.strip() for p in cleaned.split("+") if p.strip()]
    if not parts:
        return None

    mods: list[str] = []
    key: Optional[str] = None
    for part in parts:
        low = part.lower()
        if low in _MODIFIER_MAP:
            mod_tag = _MODIFIER_MAP[low]
            if mod_tag not in mods:
                mods.append(mod_tag)
            continue
        if key is not None:
            return None
        if low in _KEY_MAP:
            key = _KEY_MAP[low]
        elif len(part) == 1:
            key = part.lower()
        elif low.startswith("f") and low[1:].isdigit():
            key = f"F{low[1:]}"
        elif part.startswith("XF86"):
            # Keybinder expects bare XF86 keysyms without enclosing angle brackets.
            key = part
        else:
            key = part

    if not key:
        return None
    return "".join(mods) + key


def is_x11_session() -> bool:
    session_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    if session_type == "wayland" and not os.environ.get("DISPLAY"):
        return False
    return bool(os.environ.get("DISPLAY"))


class HotkeyManager:
    """Binds and safely rebinds global X11 shortcuts through Keybinder 3.0."""

    def __init__(self) -> None:
        self._initialized = False
        self._supported = False
        self._bound: dict[str, Callable[[], None]] = {}

    def _ensure_init(self) -> bool:
        if not _HAS_KEYBINDER or Keybinder is None or not is_x11_session():
            return False
        if not self._initialized:
            self._initialized = True
            try:
                Keybinder.init()
                self._supported = bool(Keybinder.supported())
            except Exception as exc:  # noqa: BLE001
                logger.debug("Keybinder init failed: %s", exc)
                self._supported = False
        return self._supported

    @property
    def available(self) -> bool:
        return self._ensure_init()

    def apply_bindings(self, bindings: list[tuple[str, str, Callable[[], None]]]) -> list[str]:
        """Replace all active bindings with ``(label, raw_hotkey, callback)`` entries.

        Returns labels of shortcuts that failed to bind (e.g., already grabbed by the desktop).
        """
        self.clear()
        if not self._ensure_init():
            return []

        failed: list[str] = []
        assert Keybinder is not None
        for label, raw_key, callback in bindings:
            accel = normalize_accelerator(raw_key)
            if accel is None:
                continue
            if accel in self._bound:
                logger.debug("duplicate hotkey skipped for %s: %s", label, accel)
                continue

            def _handler(_keystr: str, cb: Callable[[], None] = callback) -> None:
                GLib.idle_add(lambda fn=cb: (fn(), False)[1])

            try:
                ok = bool(Keybinder.bind(accel, _handler))
            except Exception as exc:  # noqa: BLE001
                logger.debug("hotkey bind error for %s (%s): %s", label, accel, exc)
                ok = False

            if ok:
                self._bound[accel] = callback
                logger.debug("bound hotkey %s -> %s", label, accel)
            else:
                failed.append(label)
                logger.warning("Could not grab shortcut %s (%s); likely in use by desktop.", label, raw_key)
        return failed

    def clear(self) -> None:
        if not self._supported or Keybinder is None:
            self._bound.clear()
            return
        for accel in list(self._bound.keys()):
            try:
                Keybinder.unbind(accel)
            except Exception as exc:  # noqa: BLE001
                logger.debug("hotkey unbind failed for %s: %s", accel, exc)
        self._bound.clear()
