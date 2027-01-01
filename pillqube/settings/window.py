"""Graphical GTK 3 Settings window for Pillqube."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from pillqube.core import config as config_mod
from pillqube.core.constants import (
    APP_NAME,
    APP_VERSION,
    CONFIG_DIR,
    CONFIG_FILE,
    PANEL_META,
    PANELS_VERSION,
    PanelId,
)
from pillqube.platform import autostart
from pillqube.settings import edit as edit_mod

logger = logging.getLogger(__name__)

_active_settings: Optional[SettingsWindow] = None


def _make_section_label(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.set_xalign(0.0)
    lbl.set_margin_top(10)
    lbl.set_margin_bottom(2)
    lbl.get_style_context().add_class("pq-set-section")
    return lbl


def _make_row(title: str, subtitle: str = "", control: Optional[Gtk.Widget] = None) -> Gtk.Box:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    row.get_style_context().add_class("pq-set-row")
    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
    col.set_valign(Gtk.Align.CENTER)
    t_lbl = Gtk.Label(label=title)
    t_lbl.set_xalign(0.0)
    t_lbl.get_style_context().add_class("pq-set-title")
    col.pack_start(t_lbl, False, False, 0)
    if subtitle:
        s_lbl = Gtk.Label(label=subtitle)
        s_lbl.set_xalign(0.0)
        s_lbl.set_line_wrap(True)
        s_lbl.set_max_width_chars(46)
        s_lbl.get_style_context().add_class("pq-set-sub")
        col.pack_start(s_lbl, False, False, 0)
    row.pack_start(col, True, True, 0)
    if control is not None:
        control.set_valign(Gtk.Align.CENTER)
        row.pack_end(control, False, False, 0)
    return row


class SettingsWindow:
    """Centered GTK 3 Settings dialog that edits ``config.toml`` visually."""

    def __init__(self, app_ctx: Any) -> None:
        self._app = app_ctx
        self._updating = False
        self._closed = False
        self._css_provider = Gtk.CssProvider()
        self._build_window()

    def _cfg(self) -> config_mod.Config:
        cfg = getattr(self._app, "config", None)
        return cfg if isinstance(cfg, config_mod.Config) else config_mod.Config()

    def _theme(self) -> config_mod.Theme:
        return self._cfg().active_theme()

    def _save(self, section: str, key: str, value: Any) -> bool:
        ok, err = edit_mod.save_key(section, key, value)
        if not ok:
            self._set_status(err, error=True)
            return False
        self._set_status("Saved")
        reload_fn = getattr(self._app, "reload_config", None)
        if callable(reload_fn):
            reload_fn()
        return True

    def _save_many(self, updates: list[tuple[str, str, Any]]) -> bool:
        ok, err = edit_mod.save_keys(updates)
        if not ok:
            self._set_status(err, error=True)
            return False
        self._set_status("Saved")
        reload_fn = getattr(self._app, "reload_config", None)
        if callable(reload_fn):
            reload_fn()
        return True

    def _set_status(self, message: str, *, error: bool = False) -> None:
        if self._closed:
            return
        ctx = self._status_lbl.get_style_context()
        if error:
            ctx.add_class("pq-set-err")
        else:
            ctx.remove_class("pq-set-err")
        self._status_lbl.set_text(message)

    def _apply_css(self) -> None:
        t = self._theme()
        bg = config_mod.Rgba(t.tint.r, t.tint.g, t.tint.b, 0xFF)
        row_bg = config_mod.Rgba(t.text.r, t.text.g, t.text.b, 0x0C)
        btn_bg = config_mod.Rgba(t.text.r, t.text.g, t.text.b, 0x16)
        hover_bg = config_mod.Rgba(t.text.r, t.text.g, t.text.b, 0x24)

        css = f"""
        .pq-set-win {{
            background-color: {bg.to_css()};
            color: {t.text.to_css()};
        }}
        .pq-set-sidebar {{
            background-color: {row_bg.to_css()};
            padding: 8px;
        }}
        .pq-set-section {{
            color: {t.accent.to_css()};
            font-size: 11px;
            font-weight: 700;
        }}
        .pq-set-row {{
            background-color: {row_bg.to_css()};
            border-radius: 10px;
            padding: 8px 12px;
        }}
        .pq-set-title {{
            color: {t.text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        .pq-set-sub {{
            color: {t.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-set-err {{
            color: #FF6B6B;
        }}
        .pq-set-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {t.text.to_css()};
            border: none;
            border-radius: 8px;
            padding: 4px 10px;
            font-size: 11.5px;
            font-weight: 600;
        }}
        .pq-set-btn:hover {{
            background-color: {hover_bg.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("settings CSS load failed: %s", exc)

    def _build_window(self) -> None:
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title(f"{APP_NAME} Settings")
        win.set_default_size(700, 520)
        win.set_position(Gtk.WindowPosition.CENTER)
        win.get_style_context().add_class("pq-set-win")

        screen = win.get_screen()
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 3,
        )
        self._apply_css()

        win.connect("destroy", self._on_destroyed)
        win.connect("key-press-event", self._on_key_press)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        body.set_vexpand(True)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(100)
        self._stack.set_hexpand(True)

        pages: list[tuple[str, str, Gtk.Widget]] = [
            ("general", "General", self._build_general_page()),
            ("island", "Island", self._build_island_page()),
            ("theme", "Theme", self._build_theme_page()),
            ("tabs", "Tabs", self._build_tabs_page()),
            ("popups", "Popups", self._build_popups_page()),
            ("features", "Features", self._build_features_page()),
            ("advanced", "Backup & About", self._build_advanced_page()),
        ]
        sidebar = Gtk.StackSidebar()
        sidebar.set_stack(self._stack)
        sidebar.set_size_request(155, -1)
        sidebar.get_style_context().add_class("pq-set-sidebar")

        for pid, title, widget in pages:
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroller.set_overlay_scrolling(True)
            widget.set_margin_start(16)
            widget.set_margin_end(16)
            widget.set_margin_top(12)
            widget.set_margin_bottom(14)
            scroller.add(widget)
            self._stack.add_titled(scroller, pid, title)

        body.pack_start(sidebar, False, False, 0)
        body.pack_start(self._stack, True, True, 0)

        # Footer status bar
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_margin_start(14)
        footer.set_margin_end(14)
        footer.set_margin_top(6)
        footer.set_margin_bottom(8)
        self._status_lbl = Gtk.Label(label=f"{APP_NAME} {APP_VERSION}")
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.get_style_context().add_class("pq-set-sub")

        close_btn = Gtk.Button(label="Close")
        close_btn.set_relief(Gtk.ReliefStyle.NONE)
        close_btn.get_style_context().add_class("pq-set-btn")
        close_btn.connect("clicked", lambda _b: self.close())
        footer.pack_start(self._status_lbl, True, True, 0)
        footer.pack_end(close_btn, False, False, 0)

        outer.pack_start(body, True, True, 0)
        outer.pack_start(footer, False, False, 0)
        win.add(outer)
        win.show_all()
        self._win = win

    # --- Control builders ---

    def _switch(self, initial: bool, on_change: Callable[[bool], None]) -> Gtk.Switch:
        sw = Gtk.Switch()
        sw.set_active(bool(initial))
        sw.set_state(bool(initial))
        sw.connect(
            "state-set",
            lambda _w, active: ((on_change(bool(active)) if not self._updating else None), False)[1],
        )
        return sw

    def _combo(
        self,
        options: list[tuple[str, str]],
        initial: str,
        on_change: Callable[[str], None],
    ) -> Gtk.ComboBoxText:
        cb = Gtk.ComboBoxText()
        for val, label in options:
            cb.append(val, label)
        if not cb.set_active_id(initial) and options:
            cb.set_active(0)
        cb.connect(
            "changed",
            lambda w: (on_change(w.get_active_id() or "") if not self._updating else None),
        )
        return cb

    def _spin(
        self,
        initial: float,
        low: float,
        high: float,
        step: float,
        on_change: Callable[[float], None],
        *,
        digits: int = 0,
    ) -> Gtk.SpinButton:
        adj = Gtk.Adjustment(value=initial, lower=low, upper=high, step_increment=step)
        sb = Gtk.SpinButton(adjustment=adj, climb_rate=step, digits=digits)
        sb.connect(
            "value-changed",
            lambda w: (on_change(w.get_value()) if not self._updating else None),
        )
        return sb

    def _entry(
        self,
        initial: str,
        placeholder: str,
        on_save: Callable[[str], None],
        *,
        width_chars: int = 16,
    ) -> Gtk.Entry:
        ent = Gtk.Entry()
        ent.set_text(initial)
        ent.set_placeholder_text(placeholder)
        ent.set_width_chars(width_chars)
        ent.connect("activate", lambda w: on_save(w.get_text().strip()))
        ent.connect("focus-out-event", lambda w, _e: (on_save(w.get_text().strip()), False)[1])
        return ent

    # --- Settings pages ---

    def _build_general_page(self) -> Gtk.Widget:
        cfg = self._cfg()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("STARTUP & DISPLAY"), False, False, 0)
        box.pack_start(
            _make_row(
                "Start at login",
                "Launch Pillqube automatically when you log in",
                self._switch(
                    autostart.is_enabled(),
                    lambda on: (autostart.set_enabled(on), self._save("general", "start_at_login", on)),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Show tray icon",
                "Keep Pillqube in your desktop panel next to the clock",
                self._switch(
                    cfg.general.show_tray_icon,
                    lambda on: self._save("general", "show_tray_icon", on),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Monitor",
                "Choose which display holds the island",
                self._combo(
                    [
                        ("follow", "Follow pointer"),
                        ("primary", "Primary monitor"),
                        ("other", "Secondary monitor"),
                        ("fixed", "Fixed monitor"),
                    ],
                    cfg.general.follow.value,
                    lambda val: self._save("general", "follow", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Use system accent colour",
                "Follow your desktop theme accent colour",
                self._switch(
                    cfg.general.system_accent,
                    lambda on: self._save("general", "system_accent", on),
                ),
            ),
            False,
            False,
            0,
        )

        box.pack_start(_make_section_label("WINDOW SWITCHER"), False, False, 0)
        box.pack_start(
            _make_row(
                "Alt+Tab switcher",
                "Use Pillqube's carousel (disable desktop Alt+Tab in Keyboard Settings first)",
                self._combo(
                    [("system", "Desktop default"), ("pillqube", "Pillqube carousel")],
                    cfg.general.alt_tab.value,
                    lambda val: self._save("general", "alt_tab", val),
                ),
            ),
            False,
            False,
            0,
        )
        return box

    def _build_island_page(self) -> Gtk.Widget:
        isl = self._cfg().island
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("SHAPE & BEHAVIOUR"), False, False, 0)
        box.pack_start(
            _make_row(
                "Shape",
                "Hanging notch attaches to the top edge with curved shoulders",
                self._combo(
                    [("hanging", "Hanging notch"), ("floating", "Floating pill")],
                    isl.shape.value,
                    lambda val: self._save("island", "shape", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Open on",
                "Expand by hovering briefly or only when clicked",
                self._combo(
                    [("hover", "Hover"), ("click", "Click")],
                    isl.open_on.value,
                    lambda val: self._save("island", "open_on", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Toggle hotkey",
                "Example: ctrl+alt+space or off",
                self._entry(
                    isl.key,
                    "off",
                    lambda val: self._save("island", "key", val or "off"),
                    width_chars=14,
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Idle look",
                "What the island shows when closed and no music is playing",
                self._combo(
                    [
                        ("clock", "Clock"),
                        ("pill", "Empty pill"),
                        ("line", "Slim line"),
                        ("hidden", "Hidden"),
                    ],
                    isl.idle.value,
                    lambda val: self._save("island", "idle", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Clock date format",
                "Date shown next to the time on the closed pill",
                self._combo(
                    [
                        ("day", "Day (Mon 1 Jan)"),
                        ("weekday", "Weekday (Mon)"),
                        ("short", "Short date"),
                        ("iso", "ISO (2027-01-01)"),
                        ("none", "Time only"),
                    ],
                    isl.clock_date.value,
                    lambda val: self._save("island", "clock_date", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Maximized windows",
                "Shrink to a thin line when a window is maximized",
                self._combo(
                    [("slim", "Shrink to line"), ("off", "Stay normal")],
                    isl.dodge.value,
                    lambda val: self._save("island", "dodge", val),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Hide in fullscreen",
                "Hide while watching fullscreen videos or games",
                self._switch(
                    isl.hide_in_fullscreen,
                    lambda on: self._save("island", "hide_in_fullscreen", on),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Reserve top screen strip",
                "Push maximized windows below the closed island",
                self._switch(
                    isl.reserve,
                    lambda on: self._save("island", "reserve", on),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Solid when closed",
                "Use an opaque background while collapsed",
                self._switch(
                    isl.solid,
                    lambda on: self._save("island", "solid", on),
                ),
            ),
            False,
            False,
            0,
        )

        box.pack_start(_make_section_label("TIMING & SIZE"), False, False, 0)
        box.pack_start(
            _make_row(
                "Hover delay (ms)",
                "Wait before expanding on hover",
                self._spin(isl.hover_delay_ms, 0, 2000, 50, lambda v: self._save("island", "hover_delay_ms", int(v))),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Collapse delay (ms)",
                "Wait before collapsing after the pointer leaves",
                self._spin(isl.collapse_delay_ms, 100, 3000, 50, lambda v: self._save("island", "collapse_delay_ms", int(v))),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Expanded width (px)",
                "Width of the open island",
                self._spin(isl.expanded_w, 460, 1100, 10, lambda v: self._save("island", "expanded_w", float(v))),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Expanded height (px)",
                "Height of the open island",
                self._spin(isl.expanded_h, 200, 600, 10, lambda v: self._save("island", "expanded_h", float(v))),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Clock size (%)",
                "Size of the closed pill clock",
                self._spin(isl.clock_size, 100, 140, 5, lambda v: self._save("island", "clock_size", float(v))),
            ),
            False,
            False,
            0,
        )
        return box

    def _build_theme_page(self) -> Gtk.Widget:
        cfg = self._cfg()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("APPEARANCE"), False, False, 0)
        theme_opts = [(name, name.title()) for name in cfg.theme_names()]
        box.pack_start(
            _make_row(
                "Active theme",
                "Applies immediately to the island, preview, and switcher",
                self._combo(
                    theme_opts,
                    cfg.theme,
                    lambda val: (self._save("", "theme", val), self._apply_css()),
                ),
            ),
            False,
            False,
            0,
        )
        cur_opacity = cfg.island.opacity if cfg.island.opacity is not None else cfg.active_theme().opacity()
        box.pack_start(
            _make_row(
                "Opacity (%)",
                "Override translucency for all themes (50–100)",
                self._spin(
                    cur_opacity,
                    50,
                    100,
                    5,
                    lambda v: self._save("island", "opacity", float(v)),
                ),
            ),
            False,
            False,
            0,
        )
        return box

    def _build_tabs_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.pack_start(_make_section_label("ENABLE & REORDER TABS"), False, False, 0)
        self._tabs_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.pack_start(self._tabs_list_box, False, False, 0)
        self._rebuild_tabs_list()
        return box

    def _rebuild_tabs_list(self) -> None:
        for child in self._tabs_list_box.get_children():
            self._tabs_list_box.remove(child)
            child.destroy()

        enabled = list(self._cfg().panels)
        enabled_set = set(enabled)
        ordered = [*enabled, *[p.value for p in PanelId if p.value not in enabled_set]]

        for idx, pid_str in enumerate(ordered):
            try:
                pid = PanelId(pid_str)
            except ValueError:
                continue
            title, _icon = PANEL_META[pid]
            is_on = pid_str in enabled_set
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.get_style_context().add_class("pq-set-row")
            lbl = Gtk.Label(label=title)
            lbl.set_xalign(0.0)
            lbl.set_hexpand(True)
            lbl.get_style_context().add_class("pq-set-title")

            sw = self._switch(is_on, lambda on, p=pid_str: self._toggle_panel(p, on))
            row.pack_start(lbl, True, True, 0)

            if is_on:
                pos = enabled.index(pid_str)
                up_btn = Gtk.Button(label="↑")
                up_btn.set_relief(Gtk.ReliefStyle.NONE)
                up_btn.set_sensitive(pos > 0)
                up_btn.get_style_context().add_class("pq-set-btn")
                up_btn.connect("clicked", lambda _b, p=pid_str: self._move_panel(p, -1))

                dn_btn = Gtk.Button(label="↓")
                dn_btn.set_relief(Gtk.ReliefStyle.NONE)
                dn_btn.set_sensitive(pos < len(enabled) - 1)
                dn_btn.get_style_context().add_class("pq-set-btn")
                dn_btn.connect("clicked", lambda _b, p=pid_str: self._move_panel(p, 1))

                row.pack_end(dn_btn, False, False, 0)
                row.pack_end(up_btn, False, False, 0)

            row.pack_end(sw, False, False, 4)
            self._tabs_list_box.pack_start(row, False, False, 0)
        self._tabs_list_box.show_all()

    def _toggle_panel(self, pid_str: str, enable: bool) -> None:
        cur = list(self._cfg().panels)
        if enable and pid_str not in cur:
            cur.append(pid_str)
        elif not enable and pid_str in cur and len(cur) > 1:
            cur.remove(pid_str)
        else:
            self._rebuild_tabs_list()
            return
        self._save_many([("", "panels", cur), ("", "panels_version", PANELS_VERSION)])
        self._rebuild_tabs_list()

    def _move_panel(self, pid_str: str, delta: int) -> None:
        cur = list(self._cfg().panels)
        if pid_str not in cur:
            return
        idx = cur.index(pid_str)
        nxt = idx + delta
        if not (0 <= nxt < len(cur)):
            return
        cur[idx], cur[nxt] = cur[nxt], cur[idx]
        self._save_many([("", "panels", cur), ("", "panels_version", PANELS_VERSION)])
        self._rebuild_tabs_list()

    def _build_popups_page(self) -> Gtk.Widget:
        pop = self._cfg().popups
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("LIVE POPUPS"), False, False, 0)
        for key, title, sub, val in (
            ("volume", "Volume", "Show level bar when speaker volume changes", pop.volume),
            ("mic", "Microphone", "Show banner when microphone mute changes", pop.mic),
            ("caps_lock", "Caps Lock", "Show banner when Caps Lock toggles", pop.caps_lock),
            ("brightness", "Brightness", "Show level bar when screen brightness changes", pop.brightness),
            ("bluetooth", "Bluetooth connected", "Notify when Bluetooth powers on or connects", pop.bluetooth),
            ("bluetooth_gone", "Bluetooth disconnected", "Notify when Bluetooth powers off", pop.bluetooth_gone),
            ("wifi", "Wi-Fi", "Notify when Wi-Fi toggles on or off", pop.wifi),
            ("notifications", "Notifications", "Show incoming desktop notifications in the island", pop.notifications),
        ):
            box.pack_start(
                _make_row(
                    title,
                    sub,
                    self._switch(val, lambda on, k=key: self._save("popups", k, on)),
                ),
                False,
                False,
                0,
            )
        box.pack_start(
            _make_row(
                "Duration (ms)",
                "How long popups stay visible",
                self._spin(pop.duration_ms, 500, 8000, 100, lambda v: self._save("popups", "duration_ms", int(v))),
            ),
            False,
            False,
            0,
        )
        return box

    def _build_features_page(self) -> Gtk.Widget:
        cfg = self._cfg()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("MUSIC & LYRICS"), False, False, 0)
        for key, title, val in (
            ("lyrics", "Fetch synced lyrics (LRCLIB)", cfg.music.lyrics),
            ("closed_lyrics", "Show live lyric on closed pill", cfg.music.closed_lyrics),
            ("pin_closed_lyrics", "Keep closed lyric pill expanded", cfg.music.pin_closed_lyrics),
            ("tint", "Tint island with album art colour", cfg.music.tint),
            ("clock", "Show clock beside playing track", cfg.music.clock),
            ("icons_only", "Empty state icons only", cfg.music.icons_only),
        ):
            box.pack_start(
                _make_row(title, "", self._switch(val, lambda on, k=key: self._save("music", k, on))),
                False,
                False,
                0,
            )

        box.pack_start(_make_section_label("CLIPBOARD"), False, False, 0)
        box.pack_start(
            _make_row(
                "Enable clipboard history",
                "Watch copies in the background",
                self._switch(cfg.clipboard.enabled, lambda on: self._save("clipboard", "enabled", on)),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Max items",
                "Oldest unpinned items are trimmed past this limit",
                self._spin(cfg.clipboard.max_items, 20, 1000, 10, lambda v: self._save("clipboard", "max_items", int(v))),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Capture private copies",
                "Sealed with your desktop keyring when available",
                self._switch(cfg.clipboard.capture_private, lambda on: self._save("clipboard", "capture_private", on)),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Paste on click",
                "Automatically paste into the active window after clicking a card",
                self._switch(cfg.clipboard.paste_on_click, lambda on: self._save("clipboard", "paste_on_click", on)),
            ),
            False,
            False,
            0,
        )

        box.pack_start(_make_section_label("SEARCH, SCREENSHOTS & PREVIEW"), False, False, 0)
        box.pack_start(
            _make_row(
                "Search hotkey",
                "Example: alt+space or off",
                self._entry(cfg.search.key, "alt+space", lambda v: self._save("search", "key", v or "off"), width_chars=14),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Screenshot hotkey",
                "Example: ctrl+printscreen or off",
                self._entry(cfg.screenshots.key, "ctrl+printscreen", lambda v: self._save("screenshots", "key", v or "off"), width_chars=14),
            ),
            False,
            False,
            0,
        )
        try:
            from pillqube.preview import install_nemo_action, nemo_action_installed, remove_nemo_action

            def _toggle_nemo(on: bool) -> None:
                ok = install_nemo_action() if on else remove_nemo_action()
                self._set_status(
                    "Nemo Quick Preview updated" if ok else "Could not update Nemo action",
                    error=not ok,
                )

            box.pack_start(
                _make_row(
                    "Nemo Quick Preview action",
                    "Add right-click 'Quick Preview (Pillqube)' in Nemo",
                    self._switch(nemo_action_installed(), _toggle_nemo),
                ),
                False,
                False,
                0,
            )
        except Exception:  # noqa: BLE001
            pass

        box.pack_start(_make_section_label("WIDGETS & SCREEN TIME"), False, False, 0)
        box.pack_start(
            _make_row(
                "Weather location",
                "City name for the Widgets tab",
                self._entry(cfg.widgets.place, "e.g. Bhubaneswar", lambda v: self._save("widgets", "place", v), width_chars=16),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Temperature unit",
                "",
                self._combo(
                    [("auto", "Auto"), ("celsius", "Celsius (°C)"), ("fahrenheit", "Fahrenheit (°F)")],
                    cfg.widgets.units.value,
                    lambda v: self._save("widgets", "units", v),
                ),
            ),
            False,
            False,
            0,
        )
        box.pack_start(
            _make_row(
                "Screen time history",
                "How long daily usage logs are kept",
                self._combo(
                    [
                        ("2 weeks", "2 weeks"),
                        ("3 months", "3 months"),
                        ("1 year", "1 year"),
                        ("2 years", "2 years"),
                    ],
                    cfg.screentime.keep.value,
                    lambda v: self._save("screentime", "keep", v),
                ),
            ),
            False,
            False,
            0,
        )
        return box

    def _build_advanced_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        box.pack_start(_make_section_label("CONFIGURATION"), False, False, 0)
        open_btn = Gtk.Button(label="Open file")
        open_btn.set_relief(Gtk.ReliefStyle.NONE)
        open_btn.get_style_context().add_class("pq-set-btn")
        open_btn.connect("clicked", lambda _b: self._open_config())
        box.pack_start(_make_row("Edit config.toml", str(CONFIG_FILE), open_btn), False, False, 0)

        exp_btn = Gtk.Button(label="Export…")
        exp_btn.set_relief(Gtk.ReliefStyle.NONE)
        exp_btn.get_style_context().add_class("pq-set-btn")
        exp_btn.connect("clicked", lambda _b: self._export_config())
        box.pack_start(_make_row("Backup config.toml", "Save a copy of your current settings", exp_btn), False, False, 0)

        imp_btn = Gtk.Button(label="Restore…")
        imp_btn.set_relief(Gtk.ReliefStyle.NONE)
        imp_btn.get_style_context().add_class("pq-set-btn")
        imp_btn.connect("clicked", lambda _b: self._import_config())
        box.pack_start(_make_row("Restore backup", "Load a previously exported config.toml", imp_btn), False, False, 0)

        restart_btn = Gtk.Button(label="Restart")
        restart_btn.set_relief(Gtk.ReliefStyle.NONE)
        restart_btn.get_style_context().add_class("pq-set-btn")
        restart_btn.connect("clicked", lambda _b: self._restart())
        box.pack_start(_make_row("Restart Pillqube", "Apply deep window or tray changes cleanly", restart_btn), False, False, 0)

        box.pack_start(_make_section_label("ABOUT"), False, False, 0)
        box.pack_start(
            _make_row(
                f"{APP_NAME} {APP_VERSION}",
                "Linux Mint / GTK 3 floating desktop island",
            ),
            False,
            False,
            0,
        )
        return box

    # --- Actions ---

    def _open_config(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            if not CONFIG_FILE.exists():
                CONFIG_FILE.write_text("", encoding="utf-8")
            Gio.AppInfo.launch_default_for_uri(CONFIG_FILE.as_uri(), None)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Could not open file: {exc}", error=True)

    def _export_config(self) -> None:
        dlg = Gtk.FileChooserDialog(
            title="Export config.toml",
            parent=self._win,
            action=Gtk.FileChooserAction.SAVE,
        )
        dlg.add_buttons(
            Gtk.STOCK_CANCEL,
            Gtk.ResponseType.CANCEL,
            Gtk.STOCK_SAVE,
            Gtk.ResponseType.OK,
        )
        dlg.set_current_name("pillqube-config-backup.toml")
        dlg.set_do_overwrite_confirmation(True)
        resp = dlg.run()
        dest = dlg.get_filename()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK or not dest:
            return
        try:
            shutil.copy2(CONFIG_FILE, dest)
            self._set_status(f"Exported to {Path(dest).name}")
        except OSError as exc:
            self._set_status(f"Export failed: {exc}", error=True)

    def _import_config(self) -> None:
        dlg = Gtk.FileChooserDialog(
            title="Restore config.toml backup",
            parent=self._win,
            action=Gtk.FileChooserAction.OPEN,
        )
        dlg.add_buttons(
            Gtk.STOCK_CANCEL,
            Gtk.ResponseType.CANCEL,
            Gtk.STOCK_OPEN,
            Gtk.ResponseType.OK,
        )
        resp = dlg.run()
        src = dlg.get_filename()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK or not src:
            return
        try:
            text = Path(src).read_text(encoding="utf-8")
            config_mod.parse(text)
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(text, encoding="utf-8")
            reload_fn = getattr(self._app, "reload_config", None)
            if callable(reload_fn):
                reload_fn()
            self._set_status("Backup restored")
            self._apply_css()
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Invalid backup: {exc}", error=True)

    def _restart(self) -> None:
        self.close()
        try:
            os.execv(sys.executable, [sys.executable, "-m", "pillqube.main"])
        except OSError as exc:
            logger.error("restart failed: %s", exc)

    def present(self) -> None:
        self._apply_css()
        self._win.present()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._win.destroy()

    def _on_key_press(self, _w: Gtk.Widget, ev: Gdk.EventKey) -> bool:
        if ev.keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def _on_destroyed(self, _w: Gtk.Widget) -> None:
        global _active_settings
        self._closed = True
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
        if _active_settings is self:
            _active_settings = None


def open_settings(app_ctx: Any) -> SettingsWindow:
    """Open (or raise) the singleton Pillqube Settings window."""
    global _active_settings
    if _active_settings is not None and not _active_settings._closed:
        _active_settings.present()
        return _active_settings
    _active_settings = SettingsWindow(app_ctx)
    return _active_settings
