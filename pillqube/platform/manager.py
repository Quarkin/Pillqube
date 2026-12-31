"""Orchestrates tray icon, hotkeys, X11 auto-dodge, top strut, autostart, and live popups."""

from __future__ import annotations

import inspect
import logging
import os
import sys
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

from pillqube.core.constants import CONFIG_FILE, PanelId
from pillqube.platform import autostart
from pillqube.platform.hotkeys import HotkeyManager
from pillqube.platform.popups import SystemPopupWatcher
from pillqube.platform.tray import TrayIcon
from pillqube.platform.x11_window import WindowStateWatcher, set_top_strut

logger = logging.getLogger(__name__)

_DEFAULT_TOGGLE_KEY = "Ctrl+Alt+Space"
_DEFAULT_SEARCH_KEY = "Alt+Space"
_DEFAULT_STRUT_PX = 40
_DISCOVER_INTERVAL_MS = 250
_DISCOVER_MAX_TRIES = 24


def _build_popup(
    PopupKind: Any,
    kind: str,
    title: str,
    body: str,
    icon_name: str,
    level: Optional[float],
) -> Optional[Any]:
    """Construct a PopupKind compatible with current and future app.py definitions."""
    factory = getattr(PopupKind, kind, None)
    if callable(factory):
        try:
            sig = inspect.signature(factory)
            params = list(sig.parameters.keys())
            if len(params) == 1:
                return factory(level if level is not None else title)
            if len(params) == 2:
                return factory(title, body)
        except Exception:  # noqa: BLE001
            pass

    note_factory = getattr(PopupKind, "note", None)
    if callable(note_factory):
        try:
            return note_factory(title, body, icon_name=icon_name)
        except TypeError:
            try:
                return note_factory(title, body)
            except Exception:  # noqa: BLE001
                pass

    try:
        return PopupKind(
            kind="note",
            title=title,
            body=body,
            icon_name=icon_name,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not build popup for %s: %s", kind, exc)
        return None


def _call_set_window_state(app_ctx: Any, state: str) -> None:
    """Adaptively invoke ``app_ctx.set_window_state(...)`` regardless of parameter style."""
    fn = getattr(app_ctx, "set_window_state", None)
    if not callable(fn):
        return
    is_fs = state == "fullscreen"
    is_max = state == "maximized"
    try:
        sig = inspect.signature(fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        if len(params) == 1:
            name = params[0].name.lower()
            if "full" in name:
                fn(is_fs)
            else:
                fn(state)
        elif len(params) >= 2:
            fn(is_fs, is_max)
        else:
            fn()
    except TypeError:
        try:
            fn(is_fs, is_max)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("set_window_state call failed: %s", exc)


class PlatformManager:
    """Coordinates all Batch 1 Linux Mint / X11 background integrations."""

    def __init__(self) -> None:
        self._app_ctx: Optional[Any] = None
        self._window: Optional[Gtk.Window] = None
        self._started = False
        self._stopped = False
        self._popups_muted = False
        self._discover_tries = 0
        self._discover_timer: Optional[int] = None

        self._tray = TrayIcon(
            on_toggle_island=self._toggle_island,
            on_open_tab=self._open_tab,
            on_open_config=self._open_config,
            on_reload_config=self._reload_config,
            on_toggle_popups_mute=self._set_popups_muted,
            on_toggle_autostart=self._set_autostart,
            get_autostart=autostart.is_enabled,
            get_popups_muted=lambda: self._popups_muted,
            on_restart=self._restart_app,
            on_quit=self._quit_app,
        )
        self._hotkeys = HotkeyManager()
        self._win_watch = WindowStateWatcher(self._on_window_state)
        self._popups = SystemPopupWatcher(
            on_popup=self._on_system_popup,
            is_muted=lambda: self._popups_muted,
        )

    def start(self) -> None:
        """Start platform helpers once the GTK main loop begins."""
        if self._started or self._stopped:
            return
        self._started = True
        self._tray.start()
        self._apply_hotkeys()
        self._win_watch.start()
        self._popups.start()
        self._schedule_window_discovery()

    def attach_app(self, app_ctx: Any) -> None:
        """Bind the running Pillqube app context when available."""
        if self._app_ctx is app_ctx:
            return
        self._app_ctx = app_ctx
        self._sync_from_config()
        self._apply_hotkeys()
        self._apply_top_strut()

    def _schedule_window_discovery(self) -> None:
        if self._discover_timer is not None or self._window is not None or self._stopped:
            return
        self._discover_tries = 0
        self._discover_timer = GLib.timeout_add(
            _DISCOVER_INTERVAL_MS, self._discover_window_tick
        )

    def _discover_window_tick(self) -> bool:
        if self._stopped or self._window is not None:
            self._discover_timer = None
            return False

        self._discover_tries += 1
        for win in Gtk.Window.list_toplevels():
            if not isinstance(win, Gtk.Window):
                continue
            if win.get_type_hint() == Gdk.WindowTypeHint.NORMAL or win.get_visible():
                self._window = win
                self._apply_top_strut()
                self._discover_timer = None
                return False

        if self._discover_tries >= _DISCOVER_MAX_TRIES:
            self._discover_timer = None
            return False
        return True

    def _config(self) -> Optional[Any]:
        if self._app_ctx is None:
            return None
        return getattr(self._app_ctx, "config", None)

    def _sync_from_config(self) -> None:
        cfg = self._config()
        if cfg is None:
            return
        general = getattr(cfg, "general", None)
        if general is not None and hasattr(general, "start_at_login"):
            autostart.sync_with_config(bool(general.start_at_login))
            self._tray.sync_menu_state()

    def _apply_hotkeys(self) -> None:
        cfg = self._config()
        toggle_key = _DEFAULT_TOGGLE_KEY
        search_key = _DEFAULT_SEARCH_KEY
        shot_key = "Ctrl+PrintScreen"

        if cfg is not None:
            general = getattr(cfg, "general", None)
            if general is not None:
                toggle_key = str(getattr(general, "hotkey", toggle_key) or toggle_key)
            search_cfg = getattr(cfg, "search", None)
            if search_cfg is not None:
                search_key = str(getattr(search_cfg, "hotkey", search_key) or search_key)
            shots_cfg = getattr(cfg, "screenshots", None)
            if shots_cfg is not None:
                shot_key = str(getattr(shots_cfg, "key", shot_key) or "")

        self._hotkeys.apply_bindings(
            [
                ("Toggle island", toggle_key, self._toggle_island),
                ("Search", search_key, lambda: self._open_tab(PanelId.SEARCH)),
                ("Screenshot area", shot_key, self._trigger_screenshot),
            ]
        )

    def _apply_top_strut(self) -> None:
        if self._window is None:
            return
        cfg = self._config()
        reserve = False
        height = _DEFAULT_STRUT_PX
        if cfg is not None:
            island = getattr(cfg, "island", None)
            general = getattr(cfg, "general", None)
            if island is not None and hasattr(island, "reserve_top"):
                reserve = bool(island.reserve_top)
            elif general is not None and hasattr(general, "reserve_top"):
                reserve = bool(general.reserve_top)
            if island is not None and hasattr(island, "height"):
                height = int(island.height)
        set_top_strut(self._window, height if reserve else 0)

    def _on_window_state(self, state: str) -> None:
        if self._stopped or self._app_ctx is None:
            return
        _call_set_window_state(self._app_ctx, state)

    def _popup_flag_enabled(self, kind: str) -> bool:
        cfg = self._config()
        popups_cfg = getattr(cfg, "popups", None) if cfg is not None else None
        if popups_cfg is None:
            return True
        if kind in ("volume", "mic") and hasattr(popups_cfg, "volume"):
            return bool(popups_cfg.volume)
        if kind == "brightness" and hasattr(popups_cfg, "brightness"):
            return bool(popups_cfg.brightness)
        if kind == "caps_lock" and hasattr(popups_cfg, "caps_lock"):
            return bool(popups_cfg.caps_lock)
        if kind in ("wifi", "bluetooth") and hasattr(popups_cfg, "controls"):
            return bool(popups_cfg.controls)
        return True

    def _on_system_popup(
        self,
        kind: str,
        title: str,
        body: str,
        icon_name: str,
        level: Optional[float],
    ) -> None:
        if self._stopped or self._popups_muted or self._app_ctx is None:
            return
        if not self._popup_flag_enabled(kind):
            return
        push = getattr(self._app_ctx, "push_popup", None)
        if not callable(push):
            return
        from pillqube.app import PopupKind

        popup = _build_popup(PopupKind, kind, title, body, icon_name, level)
        if popup is not None:
            push(popup)

    # --- Tray & hotkey actions ---

    def _toggle_island(self) -> None:
        if self._app_ctx is not None:
            for method_name in ("toggle", "toggle_open"):
                fn = getattr(self._app_ctx, method_name, None)
                if callable(fn):
                    fn()
                    return
            is_open = getattr(self._app_ctx, "is_open", None)
            if isinstance(is_open, bool):
                fn = getattr(self._app_ctx, "collapse" if is_open else "expand", None)
                if callable(fn):
                    fn()
                    return
        if self._window is not None:
            if self._window.get_visible():
                self._window.hide()
            else:
                self._window.show()
                self._window.present()

    def _open_tab(self, panel_id: PanelId) -> None:
        if self._app_ctx is None:
            return
        show_tab = getattr(self._app_ctx, "show_tab", None)
        if callable(show_tab):
            show_tab(panel_id)

    def _trigger_screenshot(self) -> None:
        if self._app_ctx is None:
            return
        emit = getattr(self._app_ctx, "emit_event", None)
        if callable(emit):
            emit("take_screenshot", False)

    def _open_config(self) -> None:
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not CONFIG_FILE.exists():
                CONFIG_FILE.write_text("", encoding="utf-8")
            Gio.AppInfo.launch_default_for_uri(CONFIG_FILE.as_uri(), None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not open config.toml: %s", exc)

    def _reload_config(self) -> None:
        if self._app_ctx is not None:
            reload_fn = getattr(self._app_ctx, "reload_config", None)
            if callable(reload_fn):
                reload_fn()
        self._apply_hotkeys()
        self._apply_top_strut()
        self._tray.sync_menu_state()

    def _set_popups_muted(self, muted: bool) -> None:
        self._popups_muted = bool(muted)

    def _set_autostart(self, enabled: bool) -> bool:
        return autostart.set_enabled(enabled)

    def _restart_app(self) -> None:
        self.shutdown()
        try:
            os.execv(sys.executable, [sys.executable, "-m", "pillqube.main"])
        except OSError as exc:
            logger.error("restart failed: %s", exc)
            Gtk.main_quit()

    def _quit_app(self) -> None:
        if self._app_ctx is not None:
            quit_fn = getattr(self._app_ctx, "quit", None)
            if callable(quit_fn):
                quit_fn()
                return
        Gtk.main_quit()

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._discover_timer is not None:
            GLib.source_remove(self._discover_timer)
            self._discover_timer = None
        if self._window is not None:
            set_top_strut(self._window, 0)
        self._popups.stop()
        self._win_watch.stop()
        self._hotkeys.clear()
        self._tray.stop()
