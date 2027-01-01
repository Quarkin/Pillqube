"""System tray icon using Linux Mint's XApp.StatusIcon with Gtk.StatusIcon fallback."""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

try:
    gi.require_version("XApp", "1.0")
    from gi.repository import XApp

    _HAS_XAPP = True
except (ImportError, ValueError):
    XApp = None  # type: ignore[assignment]
    _HAS_XAPP = False

from pillqube.core.constants import APP_NAME, PanelId

logger = logging.getLogger(__name__)

_ICON_CANDIDATES: tuple[str, ...] = (
    "pillqube",
    "view-grid-symbolic",
    "applications-other",
    "preferences-desktop",
    "video-display",
)


def _pick_tray_icon_name() -> str:
    theme = Gtk.IconTheme.get_default()
    if theme is None:
        return "applications-other"
    for name in _ICON_CANDIDATES:
        if theme.has_icon(name):
            return name
    return "applications-other"


class TrayIcon:
    """Desktop panel status icon with context menu for Pillqube."""

    def __init__(
        self,
        *,
        on_toggle_island: Callable[[], None],
        on_open_tab: Callable[[PanelId], None],
        on_open_config: Callable[[], None],
        on_reload_config: Callable[[], None],
        on_toggle_popups_mute: Callable[[bool], None],
        on_toggle_autostart: Callable[[bool], bool],
        get_autostart: Callable[[], bool],
        get_popups_muted: Callable[[], bool],
        on_restart: Callable[[], None],
        on_quit: Callable[[], None],
        on_open_switcher: Optional[Callable[[], None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_toggle_island = on_toggle_island
        self._on_open_tab = on_open_tab
        self._on_open_switcher = on_open_switcher
        self._on_open_settings = on_open_settings
        self._on_open_config = on_open_config
        self._on_reload_config = on_reload_config
        self._on_toggle_popups_mute = on_toggle_popups_mute
        self._on_toggle_autostart = on_toggle_autostart
        self._get_autostart = get_autostart
        self._get_popups_muted = get_popups_muted
        self._on_restart = on_restart
        self._on_quit = on_quit

        self._updating_menu = False
        self._icon: Any = None
        self._is_xapp = False
        self._menu: Optional[Gtk.Menu] = None
        self._mute_item: Optional[Gtk.CheckMenuItem] = None
        self._autostart_item: Optional[Gtk.CheckMenuItem] = None

    def start(self) -> bool:
        """Create and show the tray icon; return False if unavailable."""
        icon_name = _pick_tray_icon_name()
        menu = self._build_menu()
        self._menu = menu

        if _HAS_XAPP and XApp is not None:
            try:
                status_icon = XApp.StatusIcon()
                status_icon.set_name(APP_NAME.lower())
                status_icon.set_icon_name(icon_name)
                status_icon.set_tooltip_text(APP_NAME)
                status_icon.set_secondary_menu(menu)
                status_icon.set_visible(True)
                status_icon.connect("activate", self._on_xapp_activate)
                self._icon = status_icon
                self._is_xapp = True
                logger.debug("tray initialized via XApp.StatusIcon")
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("XApp.StatusIcon unavailable, falling back: %s", exc)

        try:
            gtk_icon = Gtk.StatusIcon()
            gtk_icon.set_from_icon_name(icon_name)
            gtk_icon.set_tooltip_text(APP_NAME)
            gtk_icon.set_visible(True)
            gtk_icon.connect("activate", self._on_gtk_activate)
            gtk_icon.connect("popup-menu", self._on_gtk_popup_menu)
            self._icon = gtk_icon
            self._is_xapp = False
            logger.debug("tray initialized via Gtk.StatusIcon")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("Gtk.StatusIcon unavailable: %s", exc)
            return False

    def sync_menu_state(self) -> None:
        """Refresh checkmarks to match current autostart and popup mute flags."""
        self._updating_menu = True
        try:
            if self._mute_item is not None:
                self._mute_item.set_active(bool(self._get_popups_muted()))
            if self._autostart_item is not None:
                self._autostart_item.set_active(bool(self._get_autostart()))
        finally:
            self._updating_menu = False

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.set_visible(False)
            except Exception:  # noqa: BLE001
                pass
            self._icon = None
        self._menu = None

    def _build_menu(self) -> Gtk.Menu:
        menu = Gtk.Menu()

        toggle_item = Gtk.MenuItem(label="Show / Hide Pillqube")
        toggle_item.connect("activate", lambda _w: self._on_toggle_island())
        menu.append(toggle_item)

        if self._on_open_settings is not None:
            settings_item = Gtk.MenuItem(label="Settings…")
            settings_item.connect("activate", lambda _w: self._on_open_settings())
            menu.append(settings_item)

        menu.append(Gtk.SeparatorMenuItem())

        for label, panel_id in (
            ("Search", PanelId.SEARCH),
            ("Quick Controls", PanelId.CONTROLS),
            ("Music", PanelId.MUSIC),
            ("Clipboard", PanelId.CLIPBOARD),
        ):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _w, pid=panel_id: self._on_open_tab(pid))
            menu.append(item)

        if self._on_open_switcher is not None:
            sw_item = Gtk.MenuItem(label="Window Switcher")
            sw_item.connect("activate", lambda _w: self._on_open_switcher())
            menu.append(sw_item)

        menu.append(Gtk.SeparatorMenuItem())

        self._mute_item = Gtk.CheckMenuItem(label="Mute live popups")
        self._mute_item.set_active(bool(self._get_popups_muted()))
        self._mute_item.connect("toggled", self._on_mute_toggled)
        menu.append(self._mute_item)

        self._autostart_item = Gtk.CheckMenuItem(label="Start at login")
        self._autostart_item.set_active(bool(self._get_autostart()))
        self._autostart_item.connect("toggled", self._on_autostart_toggled)
        menu.append(self._autostart_item)

        menu.append(Gtk.SeparatorMenuItem())

        cfg_item = Gtk.MenuItem(label="Open config.toml")
        cfg_item.connect("activate", lambda _w: self._on_open_config())
        menu.append(cfg_item)

        reload_item = Gtk.MenuItem(label="Reload config")
        reload_item.connect("activate", lambda _w: self._on_reload_config())
        menu.append(reload_item)

        restart_item = Gtk.MenuItem(label="Restart Pillqube")
        restart_item.connect("activate", lambda _w: self._on_restart())
        menu.append(restart_item)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _w: self._on_quit())
        menu.append(quit_item)

        menu.show_all()
        return menu

    def _on_xapp_activate(self, _icon: Any, button: int = 1, _time: int = 0) -> None:
        if button in (0, 1):
            self._on_toggle_island()

    def _on_gtk_activate(self, _icon: Any) -> None:
        self._on_toggle_island()

    def _on_gtk_popup_menu(self, icon: Any, button: int, activate_time: int) -> None:
        self.sync_menu_state()
        if self._menu is None:
            return
        self._menu.popup(
            None,
            None,
            Gtk.StatusIcon.position_menu,
            icon,
            button,
            activate_time,
        )

    def _on_mute_toggled(self, item: Gtk.CheckMenuItem) -> None:
        if self._updating_menu:
            return
        self._on_toggle_popups_mute(bool(item.get_active()))

    def _on_autostart_toggled(self, item: Gtk.CheckMenuItem) -> None:
        if self._updating_menu:
            return
        want = bool(item.get_active())
        ok = self._on_toggle_autostart(want)
        if not ok:
            self._updating_menu = True
            try:
                item.set_active(not want)
            finally:
                self._updating_menu = False
