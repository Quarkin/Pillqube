"""Orchestrates tray icon, settings, hotkeys, Alt+Tab switcher, X11 auto-dodge, top strut, autostart, and live popups."""

from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.constants import APP_NAME, CONFIG_DIR, CONFIG_FILE, PanelId
from pillqube.platform import autostart
from pillqube.platform.hotkeys import HotkeyManager
from pillqube.platform.popups import SystemPopupWatcher
from pillqube.platform.tray import TrayIcon
from pillqube.platform.x11_window import WindowStateWatcher, set_top_strut
from pillqube.switcher import WindowSwitcher

logger = logging.getLogger(__name__)

_DISCOVER_INTERVAL_MS = 250
_DISCOVER_MAX_TRIES = 24


def _save_start_at_login(enabled: bool) -> bool:
    """Persist ``[general] start_at_login`` in config.toml while keeping comments."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config.toml for start_at_login: %s", exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    val_toml = "true" if enabled else "false"
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(r"^(\s*start_at_login\s*=\s*)([^#\r\n]*)(#.*)?$")

    out: list[str] = []
    current_section = ""
    found_section = False
    replaced = False

    for raw_line in lines:
        ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else "")
        )
        line = raw_line[: len(raw_line) - len(ending)]

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == "general" and not replaced:
                out.append(f"start_at_login = {val_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "general":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "general" and not replaced:
            km = key_re.match(line)
            if km:
                comment = f" {km.group(3)}" if km.group(3) else ""
                out.append(f"{km.group(1)}{val_toml}{comment}{ending}")
                replaced = True
                continue

        out.append(raw_line)

    if current_section == "general" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"start_at_login = {val_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[general]{newline}start_at_login = {val_toml}{newline}")

    updated = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid start_at_login config update: %s", exc)
        return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not write start_at_login config: %s", exc)
        return False


def _build_popup(
    popup_cls: Any,
    kind: str,
    title: str,
    body: str,
    icon_name: str,
    level: Optional[float],
) -> Optional[Any]:
    """Construct the exact PopupKind matching each watcher event from popups.py."""
    try:
        if kind == "volume":
            muted = body.strip().lower() == "muted"
            lvl = (
                0.0
                if muted
                else max(0.0, min(1.0, float(level if level is not None else 0.0)))
            )
            label = body if body else ("Muted" if muted else f"{round(lvl * 100)}%")
            return popup_cls(
                kind="volume",
                title=label,
                icon_name=icon_name,
                level=lvl,
                active=not muted,
            )

        if kind == "mic":
            return popup_cls.mic(muted="muted" in title.lower())

        if kind in ("caps_lock", "caps"):
            return popup_cls.caps(on=title.strip().lower().endswith("on"))

        if kind == "brightness":
            lvl = max(0.0, min(1.0, float(level if level is not None else 0.0)))
            return popup_cls.brightness(lvl)

        if kind == "wifi":
            connected = title.strip().lower().endswith("on")
            return popup_cls.wifi("Wi-Fi", connected=connected)

        if kind == "bluetooth":
            connected = title.strip().lower().endswith("on")
            if connected:
                return popup_cls.bluetooth("Bluetooth")
            return popup_cls.bluetooth_gone("Bluetooth")

        return popup_cls.note(title, body, icon_name=icon_name)
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not build popup for %s: %s", kind, exc)
        return None


class PlatformManager:
    """Coordinates Linux Mint / X11 background integrations, settings, and the Alt+Tab carousel."""

    def __init__(self) -> None:
        self._app_ctx: Optional[Any] = None
        self._window: Optional[Gtk.Window] = None
        self._started = False
        self._stopped = False
        self._popups_muted = False
        self._alt_tab_warned = False
        self._discover_tries = 0
        self._discover_timer: Optional[int] = None

        self._switcher = WindowSwitcher(theme_getter=self._get_theme)
        self._tray = TrayIcon(
            on_toggle_island=self._toggle_island,
            on_open_tab=self._open_tab,
            on_open_switcher=lambda: self._open_switcher(reverse=False, hold_alt=False),
            on_open_settings=self._open_settings,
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
        self._resolve_window()
        if self._window is None:
            self._schedule_window_discovery()

    def attach_app(self, app_ctx: Any) -> None:
        """Bind the running Pillqube app context and subscribe to config reloads."""
        if self._app_ctx is app_ctx:
            return
        self._app_ctx = app_ctx
        register_listener = getattr(app_ctx, "register_config_listener", None)
        if callable(register_listener):
            register_listener(self._on_config_reloaded)
        self._resolve_window()
        self._sync_from_config()
        self._apply_hotkeys()
        self._apply_top_strut()

    def _get_theme(self) -> config_mod.Theme:
        cfg = self._config()
        if cfg is not None and hasattr(cfg, "active_theme"):
            return cfg.active_theme()
        return config_mod.Theme()

    def _resolve_window(self) -> Optional[Gtk.Window]:
        if self._window is not None:
            return self._window
        if self._app_ctx is not None:
            win = getattr(self._app_ctx, "window", None)
            if isinstance(win, Gtk.Window):
                self._window = win
                return win
        for win in Gtk.Window.list_toplevels():
            if isinstance(win, Gtk.Window) and win.get_title() == APP_NAME:
                self._window = win
                return win
        return None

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
        if self._resolve_window() is not None:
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

    def _on_config_reloaded(self) -> None:
        self._sync_from_config()
        self._apply_hotkeys()
        self._apply_top_strut()
        self._tray.sync_menu_state()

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
        toggle_key = "off"
        search_key = "alt+space"
        shot_key = "ctrl+printscreen"
        want_alt_tab = False

        if cfg is not None:
            general = getattr(cfg, "general", None)
            if general is not None:
                want_alt_tab = getattr(general, "alt_tab", None) is config_mod.Opens.PILLQUBE
            island_cfg = getattr(cfg, "island", None)
            if island_cfg is not None:
                toggle_key = str(getattr(island_cfg, "key", "off") or "off")
            search_cfg = getattr(cfg, "search", None)
            if search_cfg is not None:
                search_key = str(getattr(search_cfg, "key", "alt+space") or "off")
            shots_cfg = getattr(cfg, "screenshots", None)
            if shots_cfg is not None:
                shot_key = str(getattr(shots_cfg, "key", "ctrl+printscreen") or "off")

        bindings: list[tuple[str, str, Callable[[], None]]] = [
            ("Toggle island", toggle_key, self._toggle_island),
            ("Search", search_key, lambda: self._open_tab(PanelId.SEARCH)),
            ("Screenshot area", shot_key, self._trigger_screenshot),
        ]
        if want_alt_tab:
            bindings.append(
                (
                    "Window Switcher",
                    "Alt+Tab",
                    lambda: self._open_switcher(reverse=False, hold_alt=True),
                )
            )
            bindings.append(
                (
                    "Window Switcher (Reverse)",
                    "<Alt><Shift>ISO_Left_Tab",
                    lambda: self._open_switcher(reverse=True, hold_alt=True),
                )
            )

        failed = self._hotkeys.apply_bindings(bindings)
        if want_alt_tab and "Window Switcher" in failed and not self._alt_tab_warned:
            self._alt_tab_warned = True
            self._notify_alt_tab_conflict()
        elif want_alt_tab and "Window Switcher" not in failed:
            self._alt_tab_warned = False

    def _notify_alt_tab_conflict(self) -> None:
        if self._app_ctx is None:
            return
        push = getattr(self._app_ctx, "push_popup", None)
        if not callable(push):
            return
        try:
            from pillqube.app import PopupKind

            push(
                PopupKind.note(
                    "Alt+Tab is in use",
                    "Disable the desktop's Alt+Tab shortcut in Keyboard Settings to use Pillqube's switcher.",
                    icon_name="preferences-desktop-keyboard-shortcuts-symbolic",
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not push alt+tab conflict popup: %s", exc)

    def _apply_top_strut(self) -> None:
        win = self._resolve_window()
        if win is None:
            return
        cfg = self._config()
        reserve = False
        height = 0
        mon_x = 0
        mon_w: Optional[int] = None

        if cfg is not None:
            island = getattr(cfg, "island", None)
            if island is not None:
                reserve = bool(getattr(island, "reserve", False))
                collapsed_h = float(getattr(island, "collapsed_h", 34.0))
                top_offset = float(getattr(island, "top_offset", 0.0))
                shape = getattr(island, "shape", None)
                is_hanging = shape is config_mod.Shape.HANGING
                height = int(round(collapsed_h + (0.0 if is_hanging else top_offset)))

        if self._app_ctx is not None:
            mon = getattr(self._app_ctx, "monitor", None)
            if mon is not None and getattr(mon, "rect", None) is not None:
                mon_x = int(mon.rect.left)
                mon_w = int(mon.rect.width)

        set_top_strut(
            win,
            height if reserve else 0,
            monitor_x=mon_x,
            monitor_width=mon_w,
        )

    def _on_window_state(self, state: str) -> None:
        if self._stopped or self._app_ctx is None:
            return
        fn = getattr(self._app_ctx, "set_window_state", None)
        if callable(fn):
            fn(state)

    def _popup_flag_enabled(self, kind: str, title: str) -> bool:
        cfg = self._config()
        popups_cfg = getattr(cfg, "popups", None) if cfg is not None else None
        if popups_cfg is None:
            return True
        if kind == "volume":
            return bool(getattr(popups_cfg, "volume", True))
        if kind == "mic":
            return bool(getattr(popups_cfg, "mic", True))
        if kind in ("caps_lock", "caps"):
            return bool(getattr(popups_cfg, "caps_lock", True))
        if kind == "brightness":
            return bool(getattr(popups_cfg, "brightness", True))
        if kind == "wifi":
            return bool(getattr(popups_cfg, "wifi", False))
        if kind == "bluetooth":
            if title.strip().lower().endswith("off"):
                return bool(getattr(popups_cfg, "bluetooth_gone", False))
            return bool(getattr(popups_cfg, "bluetooth", True))
        if kind == "notification":
            return bool(getattr(popups_cfg, "notifications", True))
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
        if not self._popup_flag_enabled(kind, title):
            return
        push = getattr(self._app_ctx, "push_popup", None)
        if not callable(push):
            return
        from pillqube.app import PopupKind

        popup = _build_popup(PopupKind, kind, title, body, icon_name, level)
        if popup is not None:
            push(popup)

    # --- Tray & hotkey actions ---

    def _open_settings(self) -> None:
        if self._stopped or self._app_ctx is None:
            return
        try:
            from pillqube.settings import open_settings

            open_settings(self._app_ctx)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not open settings window: %s", exc)
            self._open_config()

    def _open_switcher(self, *, reverse: bool = False, hold_alt: bool = True) -> None:
        if self._stopped:
            return
        if self._app_ctx is not None and getattr(self._app_ctx, "is_open", False):
            collapse = getattr(self._app_ctx, "collapse", None)
            if callable(collapse):
                collapse()
        self._switcher.open_or_cycle(reverse=reverse, hold_alt=hold_alt)

    def _toggle_island(self) -> None:
        if self._app_ctx is not None:
            fn = getattr(self._app_ctx, "toggle", None)
            if callable(fn):
                fn()
                return
        win = self._resolve_window()
        if win is not None:
            if win.get_visible():
                win.hide()
            else:
                win.show()
                win.present()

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
                return
        self._on_config_reloaded()

    def _set_popups_muted(self, muted: bool) -> None:
        self._popups_muted = bool(muted)
        if self._app_ctx is not None:
            fn = getattr(self._app_ctx, "set_popups_muted", None)
            if callable(fn):
                fn(self._popups_muted)

    def _set_autostart(self, enabled: bool) -> bool:
        ok = autostart.set_enabled(enabled)
        if ok:
            _save_start_at_login(enabled)
            if self._app_ctx is not None:
                reload_fn = getattr(self._app_ctx, "reload_config", None)
                if callable(reload_fn):
                    reload_fn()
        return ok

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
        self._switcher.shutdown()
        if self._window is not None:
            set_top_strut(self._window, 0)
        self._popups.stop()
        self._win_watch.stop()
        self._hotkeys.clear()
        self._tray.stop()
