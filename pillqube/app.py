"""Main Pillqube application controller and GTK 3 floating/hanging island window."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import gc
import logging
import math
import os
from pathlib import Path
import signal
import time
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

import cairo

from pillqube.core import backup as backup_mod
from pillqube.core import config as config_mod
from pillqube.core import config_watch
from pillqube.core import layout
from pillqube.core.constants import (
    APP_NAME,
    APP_SLUG,
    CONFIG_FILE,
    PanelId,
    REST_DELAY_SECONDS,
    ensure_dirs,
)
from pillqube.panels.base import BasePanel
from pillqube.ui_fx import (
    OMEGA_DOT,
    OMEGA_MORPH,
    OMEGA_POPUP,
    Spring,
    paint_equalizer_bars,
    paint_island_backdrop,
)

logger = logging.getLogger(__name__)

# Timing constants (milliseconds)
FRAME_MS = 16
EQ_FRAME_MS = 90
COUNTDOWN_MS = 1000
CONFIG_RETRY_MS = 2000
DEFAULT_POPUP_DURATION_MS = 1500
NOTCH_EAR_PX = 12.0
HIDDEN_CATCH_PX = 6
TAB_SCROLL_STEP_PX = 72.0


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _contrast_ink(colour: config_mod.Rgba) -> str:
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return "#101012" if lum > 140.0 else "#FFFFFF"


# --- Core state types ---


class Presence(str, Enum):
    NORMAL = "normal"
    SLIM = "slim"
    FULLSCREEN_CLOCK = "fullscreen_clock"
    HIDDEN = "hidden"

    def blocks_island(self) -> bool:
        return self in (Presence.HIDDEN, Presence.FULLSCREEN_CLOCK)


@dataclass(frozen=True)
class MonitorInfo:
    id: str
    rect: layout.RectI
    workarea: Optional[layout.RectI] = None
    scale: float = 1.0
    primary: bool = False


@dataclass(frozen=True)
class StripIndicator:
    icon_name: str = "preferences-system-notifications-symbolic"
    badge: Optional[str] = None
    color: Optional[config_mod.Rgba] = None


@dataclass(frozen=True)
class LiveInfo:
    title: str = ""
    artist: str = ""
    playing: bool = False
    color: config_mod.Rgba = field(
        default_factory=lambda: config_mod.Rgba(0x7A, 0xC8, 0xFF, 0xFF)
    )
    art_path: Optional[str] = None
    has_lyrics: bool = False
    lyric: Optional[str] = None
    next_lyric_ms: Optional[int] = None


@dataclass(frozen=True)
class PopupKind:
    kind: str
    title: str = ""
    body: str = ""
    app: str = ""
    app_id: str = ""
    icon_name: str = "dialog-information-symbolic"
    level: Optional[float] = None
    active: Optional[bool] = None
    battery: Optional[int] = None
    wait_allowed: bool = False

    @property
    def size(self) -> layout.SizeClass:
        if self.kind in ("volume", "mic", "caps", "caps_lock", "brightness"):
            return layout.SizeClass.LEVEL
        return layout.SizeClass.POPUP

    def can_wait(self) -> bool:
        return self.wait_allowed or self.kind == "reminder"

    @classmethod
    def volume(cls, level: float, muted: bool = False) -> PopupKind:
        clamped = max(0.0, min(1.0, float(level)))
        label = "Muted" if muted else f"{round(clamped * 100)}%"
        if muted or clamped <= 0.0:
            icon = "audio-volume-muted-symbolic"
        elif clamped < 0.34:
            icon = "audio-volume-low-symbolic"
        elif clamped < 0.67:
            icon = "audio-volume-medium-symbolic"
        else:
            icon = "audio-volume-high-symbolic"
        return cls(
            kind="volume",
            title=label,
            icon_name=icon,
            level=0.0 if muted else clamped,
            active=not muted,
        )

    @classmethod
    def mic(cls, muted: bool) -> PopupKind:
        return cls(
            kind="mic",
            title="Mic muted" if muted else "Mic on",
            icon_name=(
                "microphone-sensitivity-muted-symbolic"
                if muted
                else "audio-input-microphone-symbolic"
            ),
            active=not muted,
        )

    @classmethod
    def caps(cls, on: bool) -> PopupKind:
        return cls(
            kind="caps",
            title="Caps Lock on" if on else "Caps Lock off",
            icon_name="input-keyboard-symbolic",
            active=on,
        )

    @classmethod
    def brightness(cls, level: float) -> PopupKind:
        clamped = max(0.0, min(1.0, float(level)))
        return cls(
            kind="brightness",
            title=f"{round(clamped * 100)}%",
            icon_name="display-brightness-symbolic",
            level=clamped,
        )

    @classmethod
    def bluetooth(cls, name: str, battery: Optional[int] = None) -> PopupKind:
        detail = f"{battery}% battery" if battery is not None else "Connected"
        return cls(
            kind="bluetooth",
            title=name or "Bluetooth device",
            body=detail,
            icon_name="bluetooth-active-symbolic",
            battery=battery,
        )

    @classmethod
    def bluetooth_gone(cls, name: str) -> PopupKind:
        return cls(
            kind="bluetooth_gone",
            title=name or "Bluetooth device",
            body="Disconnected",
            icon_name="bluetooth-disabled-symbolic",
        )

    @classmethod
    def wifi(cls, name: str, connected: bool) -> PopupKind:
        return cls(
            kind="wifi",
            title=name or "Wi-Fi",
            body="Connected" if connected else "Disconnected",
            icon_name=(
                "network-wireless-signal-excellent-symbolic"
                if connected
                else "network-wireless-offline-symbolic"
            ),
            active=connected,
        )

    @classmethod
    def notification(
        cls,
        app: str,
        title: str,
        body: str = "",
        app_id: str = "",
    ) -> PopupKind:
        return cls(
            kind="notification",
            app=app,
            app_id=app_id,
            title=title or app,
            body=body,
            icon_name="preferences-system-notifications-symbolic",
        )

    @classmethod
    def reminder(cls, what: str, when: str = "") -> PopupKind:
        return cls(
            kind="reminder",
            title=what,
            body=when,
            icon_name="alarm-symbolic",
            wait_allowed=True,
        )

    @classmethod
    def note(
        cls,
        title: str,
        detail: str = "",
        icon_name: str = "dialog-information-symbolic",
    ) -> PopupKind:
        return cls(kind="note", title=title, body=detail, icon_name=icon_name)

    @classmethod
    def error(cls, message: str) -> PopupKind:
        return cls(
            kind="error",
            title=APP_NAME,
            body=message,
            icon_name="dialog-warning-symbolic",
        )


class PopupQueue:
    """FIFO popup queue with expiry timestamps and in-place level updates."""

    def __init__(self) -> None:
        self._items: list[tuple[PopupKind, int]] = []
        self._deadline_ms: Optional[int] = None

    def push(self, popup: PopupKind, now_ms: int, duration_ms: int) -> None:
        dur = max(150, int(duration_ms))
        if not self._items:
            self._items.append((popup, dur))
            self._deadline_ms = now_ms + dur
            return
        if (
            popup.size is layout.SizeClass.LEVEL
            and self._items[0][0].kind == popup.kind
        ):
            self._items[0] = (popup, dur)
            self._deadline_ms = now_ms + dur
            return
        self._items.append((popup, dur))

    def current_allowed(
        self,
        now_ms: int,
        allowed: Callable[[PopupKind], bool],
    ) -> Optional[PopupKind]:
        while self._items and self._deadline_ms is not None and now_ms >= self._deadline_ms:
            self._items.pop(0)
            self._deadline_ms = (now_ms + self._items[0][1]) if self._items else None
        while self._items and not allowed(self._items[0][0]):
            self._items.pop(0)
            self._deadline_ms = (now_ms + self._items[0][1]) if self._items else None
        return self._items[0][0] if self._items else None

    def current(self, now_ms: int) -> Optional[PopupKind]:
        return self.current_allowed(now_ms, lambda _p: True)

    def deadline(self) -> Optional[int]:
        return self._deadline_ms


class HoverDwell:
    """Requires the pointer to remain inside the island for ``delay_ms``."""

    def __init__(self) -> None:
        self._entered_at_ms: Optional[int] = None
        self._blocked_until_leave = False

    def block_until_leave(self) -> None:
        self._entered_at_ms = None
        self._blocked_until_leave = True

    def reset(self) -> None:
        self._entered_at_ms = None
        self._blocked_until_leave = False

    def update(self, inside: bool, now_ms: int, delay_ms: int) -> bool:
        if not inside:
            self._entered_at_ms = None
            self._blocked_until_leave = False
            return False
        if self._blocked_until_leave:
            return False
        if self._entered_at_ms is None:
            self._entered_at_ms = now_ms
        return (now_ms - self._entered_at_ms) >= max(0, int(delay_ms))


# --- Helpers ---


def panel_ids(cfg: config_mod.Config) -> list[PanelId]:
    order: list[PanelId] = []
    seen: set[PanelId] = set()
    for raw_name in cfg.panels:
        try:
            pid = PanelId(raw_name)
        except ValueError:
            continue
        if pid in seen:
            continue
        seen.add(pid)
        order.append(pid)
    return order or [PanelId.MUSIC]


def compute_presence(
    fullscreen: bool,
    maximized: bool,
    cfg: config_mod.IslandCfg,
) -> Presence:
    if fullscreen:
        if cfg.fullscreen_clock:
            return Presence.FULLSCREEN_CLOCK
        if cfg.hide_in_fullscreen:
            return Presence.HIDDEN
    if maximized and cfg.dodge is config_mod.Dodge.SLIM:
        return Presence.SLIM
    return Presence.NORMAL


def solid_closed(enabled: bool, size: layout.SizeClass) -> bool:
    return enabled and size is not layout.SizeClass.EXPANDED


def solid_of(theme: config_mod.Theme) -> config_mod.Theme:
    return config_mod.Theme(
        backdrop=config_mod.Backdrop.SOLID,
        tint=config_mod.Rgba(theme.tint.r, theme.tint.g, theme.tint.b, 0xFF),
        text=theme.text,
        subtext=theme.subtext,
        accent=theme.accent,
        chosen=theme.chosen,
    )


def clock_texts(date_mode: config_mod.ClockDate) -> tuple[str, str]:
    now = datetime.now()
    t_str = now.strftime("%H:%M")
    if date_mode is config_mod.ClockDate.NONE:
        return (t_str, "")
    if date_mode is config_mod.ClockDate.WEEKDAY:
        return (t_str, now.strftime("%a"))
    if date_mode is config_mod.ClockDate.SHORT:
        return (t_str, now.strftime("%x"))
    if date_mode is config_mod.ClockDate.ISO:
        return (t_str, now.date().isoformat())
    return (t_str, f"{now.strftime('%a')} {now.day} {now.strftime('%b')}")


def delay_to_next_minute_ms() -> int:
    now = datetime.now()
    remaining_s = 60.0 - (now.second + now.microsecond / 1_000_000.0)
    return max(250, int(remaining_s * 1000.0) + 50)


def _animations_enabled() -> bool:
    settings = Gtk.Settings.get_default()
    if settings is None:
        return True
    try:
        return bool(settings.get_property("gtk-enable-animations"))
    except Exception:  # noqa: BLE001
        return True


def _rounded_rect(
    cr: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
) -> None:
    if w <= 0.0 or h <= 0.0:
        return
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _load_config(
    path: Path,
) -> tuple[config_mod.Config, Optional[str], Optional[config_mod.ConfigError]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (config_mod.Config(), "", None)
    except (OSError, UnicodeDecodeError) as exc:
        cfg = config_mod.Config()
        cfg.screentime.keep = config_mod.KeepTime.TWO_YEARS
        return (cfg, None, config_mod.ConfigError(f"can't be read: {exc}"))
    try:
        return (config_mod.parse(text), text, None)
    except config_mod.ConfigError as exc:
        cfg = config_mod.Config()
        cfg.screentime.keep = config_mod.KeepTime.TWO_YEARS
        return (cfg, text, exc)


def _enumerate_monitors() -> list[MonitorInfo]:
    display = Gdk.Display.get_default()
    if display is None:
        return []
    primary = display.get_primary_monitor()
    monitors: list[MonitorInfo] = []
    for idx in range(display.get_n_monitors()):
        mon = display.get_monitor(idx)
        geo = mon.get_geometry()
        wa = mon.get_workarea()
        model = mon.get_model() or f"monitor-{idx}"
        monitors.append(
            MonitorInfo(
                id=f"{idx}:{model}",
                rect=layout.RectI.from_xywh(geo.x, geo.y, geo.width, geo.height),
                workarea=layout.RectI.from_xywh(wa.x, wa.y, wa.width, wa.height),
                scale=float(max(1, mon.get_scale_factor())),
                primary=(mon == primary) or (primary is None and idx == 0),
            )
        )
    return monitors


def _pointer_position() -> Optional[tuple[int, int]]:
    display = Gdk.Display.get_default()
    if display is None:
        return None
    seat = display.get_default_seat()
    if seat is None or seat.get_pointer() is None:
        return None
    _scr, x, y = seat.get_pointer().get_position()
    return (int(x), int(y))


def _pick_monitor(
    cfg: config_mod.Config,
    monitors: list[MonitorInfo],
    cursor_xy: Optional[tuple[int, int]],
) -> MonitorInfo:
    if not monitors:
        return MonitorInfo(
            id="default",
            rect=layout.RectI(0, 0, 1920, 1080),
            workarea=layout.RectI(0, 0, 1920, 1080),
            scale=1.0,
            primary=True,
        )
    mode = cfg.general.follow
    if mode is config_mod.FollowMode.FIXED and cfg.general.fixed_monitor:
        wanted = cfg.general.fixed_monitor.lower()
        for mon in monitors:
            if wanted in mon.id.lower():
                return mon
    if mode is config_mod.FollowMode.PRIMARY:
        for mon in monitors:
            if mon.primary:
                return mon
    if mode is config_mod.FollowMode.OTHER:
        for mon in monitors:
            if not mon.primary:
                return mon
    if cursor_xy is not None:
        for mon in monitors:
            if mon.rect.contains(cursor_xy[0], cursor_xy[1]):
                return mon
    for mon in monitors:
        if mon.primary:
            return mon
    return monitors[0]


def _popup_target_tab(popup: PopupKind) -> Optional[PanelId]:
    if popup.kind == "notification":
        return PanelId.NOTIFICATIONS
    if popup.kind == "reminder":
        return PanelId.CALENDAR
    if popup.kind == "note" and popup.title == "Time's up":
        return PanelId.WIDGETS
    return None


# --- Panel registry ---


PanelFactory = Callable[[Any], BasePanel]
_PANEL_FACTORIES: dict[PanelId, PanelFactory] = {}


def register_panel_factory(panel_id: PanelId, factory: PanelFactory) -> None:
    _PANEL_FACTORIES[panel_id] = factory


class PlaceholderPanel(BasePanel):
    def __init__(self, app_ctx: Any, panel_id: PanelId) -> None:
        self.panel_id = panel_id
        super().__init__(app_ctx)

    def build(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        title = Gtk.Label(label=self.title)
        title.get_style_context().add_class("pq-title")
        box.pack_start(title, False, False, 0)
        return box


def arrange_panels(
    ids: list[PanelId],
    existing: list[BasePanel],
    app_ctx: Any,
) -> list[BasePanel]:
    by_id: dict[PanelId, BasePanel] = {p.panel_id: p for p in existing}
    arranged: list[BasePanel] = []
    kept_ids: set[PanelId] = set()
    for pid in ids:
        kept_ids.add(pid)
        panel = by_id.get(pid)
        if panel is None:
            factory = _PANEL_FACTORIES.get(pid)
            panel = factory(app_ctx) if factory is not None else PlaceholderPanel(app_ctx, pid)
        arranged.append(panel)
    for pid, panel in by_id.items():
        if pid not in kept_ids:
            panel.shutdown()
    return arranged


# --- Main Pillqube GTK 3 Application ---


class PillqubeApp:
    """Owns configuration, curved/spring-animated island window, popups, and panels."""

    def __init__(self) -> None:
        ensure_dirs()
        backup_mod.finish()

        cfg, cfg_text, startup_err = _load_config(CONFIG_FILE)
        self.cfg = config_mod.ConfigHolder(cfg)
        self._config_text: Optional[str] = cfg_text
        self._config_listeners: list[Callable[[], None]] = []
        self._monitors: list[MonitorInfo] = _enumerate_monitors()
        self._monitor: MonitorInfo = _pick_monitor(
            self.cfg.current, self._monitors, _pointer_position()
        )

        self._size: layout.SizeClass = layout.SizeClass.IDLE
        self._presence: Presence = Presence.NORMAL
        self._fullscreen = False
        self._maximized = False
        self._dwell = HoverDwell()
        self._hover_blocked = False
        self._paused = False
        self._popups_muted = False
        self._shutting_down = False
        self._pointer_inside = False
        self._menu_open = False
        self._active_popup: Optional[PopupKind] = None
        self._last_geom: Optional[tuple[int, int, int, int]] = None

        # Spring morphing & sliding tab dot state
        self._anim_w = Spring(self.cfg.current.island.collapsed_w)
        self._anim_h = Spring(self.cfg.current.island.collapsed_h)
        self._anim_r = Spring(self.cfg.current.island.radius_collapsed)
        self._dot_x = Spring(0.0)
        self._dot_target_x = 0.0
        self._dot_ready = False
        self._dot_visible = False
        self._anim_timer: Optional[int] = None
        self._last_frame_s: Optional[float] = None
        self._target_w = self.cfg.current.island.collapsed_w
        self._target_h = self.cfg.current.island.collapsed_h
        self._target_r = self.cfg.current.island.radius_collapsed

        # Live music & equaliser state
        self._live_info: Optional[LiveInfo] = None
        self._live_art_path: Optional[str] = None
        self._live_art_pb: Optional[GdkPixbuf.Pixbuf] = None
        self._eq_phase = 0.0
        self._eq_timer: Optional[int] = None

        # Strip badge dynamic styling cache
        self._badge_css_sig: Optional[tuple[int, int, int, int]] = None

        # Popups & panels
        self._popups = PopupQueue()
        self._waiting: list[PopupKind] = []
        self._panels: list[BasePanel] = arrange_panels(
            panel_ids(self.cfg.current), [], self
        )
        self._active = 0
        self._tab_buttons: list[Gtk.Button] = []

        # Timers (event-driven hover timer instead of continuous idle polling)
        self._hover_timer: Optional[int] = None
        self._collapse_timer: Optional[int] = None
        self._popup_timer: Optional[int] = None
        self._clock_timer: Optional[int] = None
        self._countdown_timer: Optional[int] = None
        self._rest_timer: Optional[int] = None
        self._config_timer: Optional[int] = None
        self._signal_sources: list[int] = []

        self._css_provider = Gtk.CssProvider()
        self._badge_css_provider = Gtk.CssProvider()
        self._build_window()
        self._connect_display_signals()

        self._watcher = config_watch.ConfigWatcher(
            on_change=self.reload_config,
            config_file=CONFIG_FILE,
        )
        self._watcher.start()

        self._apply_theme_css()
        self._rebuild_tabs()
        self._transition_to(self._rest_size(), animate=False)
        self._apply_idle_visibility()
        self._schedule_clock_tick()
        self._schedule_rest()

        if self._config_text is None:
            self._schedule_config_retry()
        if startup_err is not None:
            self.push_popup(PopupKind.error(str(startup_err)))

    # --- Public API used by panels and PlatformManager ---

    @property
    def config(self) -> config_mod.Config:
        return self.cfg.current

    @property
    def window(self) -> Gtk.Window:
        return self._win

    @property
    def monitor(self) -> MonitorInfo:
        return self._monitor

    @property
    def size(self) -> layout.SizeClass:
        return self._size

    @property
    def presence(self) -> Presence:
        return self._presence

    @property
    def is_open(self) -> bool:
        return self._size is layout.SizeClass.EXPANDED

    def register_config_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._config_listeners:
            self._config_listeners.append(callback)

    def set_popups_muted(self, muted: bool) -> None:
        self._popups_muted = bool(muted)
        if self._popups_muted and self._size.is_popup():
            self._active_popup = None
            if not self.is_open:
                self._transition_to(self._rest_size(), animate=True)
                self._schedule_hover_expand()

    def expand(self, *, present: bool = False) -> None:
        if self._paused or self._presence.blocks_island():
            return
        self._cancel_hover_timer()
        self._cancel_collapse_timer()
        self._cancel_rest_timer()
        self._stop_countdown_timer()
        self._active_popup = None
        if not self._win.get_visible():
            self._win.show()
        self._transition_to(layout.SizeClass.EXPANDED, animate=True)
        if 0 <= self._active < len(self._panels):
            self._panels[self._active].on_open()
        self._win.set_accept_focus(True)
        if present:
            self._win.present()
        GLib.idle_add(self._ensure_active_tab_visible)

    def collapse(self) -> None:
        self._cancel_collapse_timer()
        self._cancel_hover_timer()
        if self._size is not layout.SizeClass.EXPANDED:
            return
        if 0 <= self._active < len(self._panels):
            self._panels[self._active].on_close()
        self._win.set_focus(None)
        self._win.set_accept_focus(False)
        self._hover_blocked = True
        self._dwell.block_until_leave()
        self._refresh_strip_extras()
        self._transition_to(self._rest_size(), animate=True)
        self._apply_idle_visibility()
        self._schedule_rest()
        if self._waiting:
            queued = list(self._waiting)
            self._waiting.clear()
            for popup in queued:
                self.push_popup(popup)

    def toggle(self) -> None:
        if self.is_open:
            self.collapse()
        else:
            self.expand(present=True)

    def toggle_open(self) -> None:
        self.toggle()

    def show_tab(self, panel_id: PanelId, *, present: bool = True) -> None:
        for idx, panel in enumerate(self._panels):
            if panel.panel_id is panel_id:
                self._select_tab(idx)
                self.expand(present=present)
                if present and panel_id is PanelId.SEARCH:
                    focus_fn = getattr(panel, "focus_search", None)
                    if callable(focus_fn):
                        GLib.idle_add(lambda fn=focus_fn: (fn(), False)[1])
                return

    def set_window_state(self, state: str | bool, maximized: bool = False) -> None:
        if isinstance(state, str):
            low = state.strip().lower()
            self._fullscreen = low == "fullscreen"
            self._maximized = low == "maximized"
        else:
            self._fullscreen = bool(state)
            self._maximized = bool(maximized)

        new_presence = compute_presence(
            self._fullscreen, self._maximized, self.config.island
        )
        if new_presence is self._presence:
            return
        was_blocked = self._presence.blocks_island()
        self._presence = new_presence

        if new_presence.blocks_island():
            self._cancel_hover_timer()
            self._stop_eq_timer()
            if new_presence is Presence.HIDDEN and not self.is_open:
                self._win.hide()
                return
        else:
            if not self._win.get_visible():
                self._win.show()
            if was_blocked:
                if self._is_live():
                    self._start_eq_timer()
                self._schedule_hover_expand()

        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)
            self._apply_idle_visibility()

    def push_popup(self, popup: PopupKind) -> None:
        if self._shutting_down:
            return
        if self._popups_muted and popup.kind != "error":
            return
        if self.is_open or self._presence.blocks_island():
            if popup.can_wait():
                self._waiting.append(popup)
            self._refresh_strip_extras()
            return
        dur = self.config.popups.duration_ms or DEFAULT_POPUP_DURATION_MS
        self._popups.push(popup, _monotonic_ms(), dur)
        self._refresh_strip_extras()
        self._show_active_popup()

    def emit_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "live_info":
            self._update_live_info(payload)
            return
        if event_name == "wallpaper_colours":
            self._apply_theme_css()
            self._win.queue_draw()
        for panel in self._panels:
            try:
                panel.on_event(event_name, payload)
            except Exception as exc:  # noqa: BLE001
                logger.debug("panel event error (%s): %s", event_name, exc)
        if event_name in ("notifications_updated", "reminders_changed"):
            self._refresh_strip_extras()

    def reload_config(self) -> None:
        cfg, cfg_text, err = _load_config(CONFIG_FILE)
        if err is not None:
            if cfg_text is None:
                self._schedule_config_retry()
            self.push_popup(PopupKind.error(str(err)))
            return
        self._cancel_config_retry()
        self._config_text = cfg_text
        self.cfg.reload(cfg_text or "")
        new_ids = panel_ids(self.config)
        self._panels = arrange_panels(new_ids, self._panels, self)
        self._active = min(self._active, max(0, len(self._panels) - 1))
        self._refresh_monitors()
        self._apply_theme_css()
        self._rebuild_tabs()
        self.emit_event("config_changed", None)
        for listener in list(self._config_listeners):
            try:
                listener()
            except Exception as exc:  # noqa: BLE001
                logger.debug("config listener failed: %s", exc)
        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)
            self._apply_idle_visibility()
        if self.config.island.open_on is config_mod.OpenOn.HOVER:
            self._schedule_hover_expand()
        else:
            self._cancel_hover_timer()
        self._win.queue_draw()

    def quit(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._watcher.stop()
        for timer_id in (
            self._hover_timer,
            self._collapse_timer,
            self._popup_timer,
            self._clock_timer,
            self._countdown_timer,
            self._rest_timer,
            self._config_timer,
            self._anim_timer,
            self._eq_timer,
        ):
            if timer_id is not None:
                GLib.source_remove(timer_id)
        for panel in self._panels:
            try:
                panel.shutdown()
            except Exception:  # noqa: BLE001
                pass
        Gtk.main_quit()

    # --- Window construction ---

    def _build_window(self) -> None:
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title(APP_NAME)
        win.set_role(APP_SLUG)
        win.set_decorated(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.stick()
        win.set_resizable(True)
        win.set_accept_focus(False)
        win.set_app_paintable(True)

        geom = Gdk.Geometry()
        geom.min_width = 1
        geom.min_height = 1
        win.set_geometry_hints(None, geom, Gdk.WindowHints.MIN_SIZE)

        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            win.set_visual(visual)

        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._badge_css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2,
        )

        win.connect("draw", self._on_window_draw)
        win.connect("destroy", lambda _w: self.quit())
        win.connect("enter-notify-event", self._on_pointer_enter)
        win.connect("leave-notify-event", self._on_pointer_leave)
        win.connect("button-press-event", self._on_button_press)
        win.connect("key-press-event", self._on_key_press)
        win.add_events(
            Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
        )

        # Outer non-propagating clipper so GTK never blocks shrinking to collapsed/slim sizes.
        outer_clip = Gtk.ScrolledWindow()
        outer_clip.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
        outer_clip.set_overlay_scrolling(False)
        outer_clip.set_kinetic_scrolling(False)
        outer_clip.set_propagate_natural_width(False)
        outer_clip.set_propagate_natural_height(False)
        outer_clip.set_min_content_width(1)
        outer_clip.set_min_content_height(1)
        outer_clip.get_style_context().add_class("pq-clear")

        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_homogeneous(False)
        self._mode_stack.set_hhomogeneous(False)
        self._mode_stack.set_vhomogeneous(False)
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._mode_stack.set_transition_duration(110)

        # 1. Slim line
        self._slim_box = Gtk.Box()
        self._mode_stack.add_named(self._slim_box, "slim")

        # 2. Empty pill (idle = "pill" or hidden hover catch zone)
        self._pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pill_box.set_halign(Gtk.Align.CENTER)
        self._pill_box.set_valign(Gtk.Align.CENTER)
        self._pill_countdown = Gtk.Label()
        self._pill_countdown.set_name("pq-countdown")
        self._pill_countdown.set_no_show_all(True)
        self._pill_badge_box = self._make_badge_box()
        self._pill_box.pack_start(self._pill_countdown, False, False, 0)
        self._pill_box.pack_start(self._pill_badge_box, False, False, 0)
        self._mode_stack.add_named(self._pill_box, "pill")

        # 3. Idle clock
        self._idle_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._idle_box.set_halign(Gtk.Align.CENTER)
        self._idle_box.set_valign(Gtk.Align.CENTER)
        self._idle_time = Gtk.Label()
        self._idle_time.set_name("pq-idle-time")
        self._idle_day = Gtk.Label()
        self._idle_day.set_name("pq-idle-day")
        self._idle_day.set_no_show_all(True)
        self._idle_countdown = Gtk.Label()
        self._idle_countdown.set_name("pq-countdown")
        self._idle_countdown.set_no_show_all(True)
        self._idle_badge_box = self._make_badge_box()
        self._idle_box.pack_start(self._idle_time, False, False, 0)
        self._idle_box.pack_start(self._idle_day, False, False, 0)
        self._idle_box.pack_start(self._idle_countdown, False, False, 0)
        self._idle_box.pack_start(self._idle_badge_box, False, False, 0)
        self._mode_stack.add_named(self._idle_box, "idle")

        # 4. Closed live music pill (rounded art + lyric/title + clock + countdown + badge + equaliser)
        self._live_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._live_box.set_valign(Gtk.Align.CENTER)
        self._live_box.set_margin_start(14)
        self._live_box.set_margin_end(14)

        self._live_art_area = Gtk.DrawingArea()
        self._live_art_area.set_size_request(22, 22)
        self._live_art_area.set_valign(Gtk.Align.CENTER)
        self._live_art_area.connect("draw", self._on_draw_live_art)

        self._live_text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._live_text_col.set_valign(Gtk.Align.CENTER)
        self._live_primary = Gtk.Label()
        self._live_primary.set_name("pq-live-primary")
        self._live_primary.set_xalign(0.0)
        self._live_primary.set_ellipsize(Pango.EllipsizeMode.END)
        self._live_secondary = Gtk.Label()
        self._live_secondary.set_name("pq-live-secondary")
        self._live_secondary.set_xalign(0.0)
        self._live_secondary.set_ellipsize(Pango.EllipsizeMode.END)
        self._live_text_col.pack_start(self._live_primary, False, False, 0)
        self._live_text_col.pack_start(self._live_secondary, False, False, 0)

        self._live_clock = Gtk.Label()
        self._live_clock.set_name("pq-idle-time")
        self._live_clock.set_no_show_all(True)
        self._live_countdown = Gtk.Label()
        self._live_countdown.set_name("pq-countdown")
        self._live_countdown.set_no_show_all(True)
        self._live_badge_box = self._make_badge_box()

        self._eq_area = Gtk.DrawingArea()
        self._eq_area.set_size_request(20, 18)
        self._eq_area.set_valign(Gtk.Align.CENTER)
        self._eq_area.connect("draw", self._on_draw_equalizer)

        self._live_box.pack_start(self._live_art_area, False, False, 0)
        self._live_box.pack_start(self._live_text_col, True, True, 0)
        self._live_box.pack_start(self._live_clock, False, False, 0)
        self._live_box.pack_start(self._live_countdown, False, False, 0)
        self._live_box.pack_start(self._live_badge_box, False, False, 0)
        self._live_box.pack_end(self._eq_area, False, False, 0)
        self._mode_stack.add_named(self._live_box, "live")

        # 5. Popup view (level bar or two-line notification)
        self._popup_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._popup_box.set_valign(Gtk.Align.CENTER)
        self._popup_box.set_margin_start(18)
        self._popup_box.set_margin_end(18)
        self._popup_icon = Gtk.Image()
        self._popup_icon.set_pixel_size(20)
        popup_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        popup_col.set_valign(Gtk.Align.CENTER)
        self._popup_title = Gtk.Label()
        self._popup_title.set_name("pq-popup-title")
        self._popup_title.set_xalign(0.0)
        self._popup_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._popup_body = Gtk.Label()
        self._popup_body.set_name("pq-popup-body")
        self._popup_body.set_xalign(0.0)
        self._popup_body.set_ellipsize(Pango.EllipsizeMode.END)
        self._popup_body.set_no_show_all(True)
        self._popup_bar = Gtk.ProgressBar()
        self._popup_bar.set_name("pq-popup-bar")
        self._popup_bar.set_no_show_all(True)
        popup_col.pack_start(self._popup_title, False, False, 0)
        popup_col.pack_start(self._popup_body, False, False, 0)
        popup_col.pack_start(self._popup_bar, False, False, 0)
        self._popup_box.pack_start(self._popup_icon, False, False, 0)
        self._popup_box.pack_start(popup_col, True, True, 0)
        self._mode_stack.add_named(self._popup_box, "popup")

        # 6. Expanded tabbed shell with sliding active tab dot
        self._expanded_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._expanded_box.set_margin_start(18)
        self._expanded_box.set_margin_end(18)
        self._expanded_box.set_margin_top(10)
        self._expanded_box.set_margin_bottom(12)

        self._tab_scroller = Gtk.ScrolledWindow()
        self._tab_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._tab_scroller.set_overlay_scrolling(True)
        self._tab_scroller.set_propagate_natural_width(False)
        self._tab_scroller.set_min_content_height(24)
        self._tab_scroller.get_style_context().add_class("pq-clear")
        self._tab_scroller.add_events(Gdk.EventMask.SCROLL_MASK)
        self._tab_scroller.connect("scroll-event", self._on_tab_bar_scroll)
        hadj = self._tab_scroller.get_hadjustment()
        if hadj is not None:
            hadj.connect("value-changed", self._on_tab_scroll_changed)

        self._tab_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._tab_bar.set_halign(Gtk.Align.CENTER)
        self._tab_bar.connect(
            "size-allocate",
            lambda *_a: self._sync_dot_to_active(snap=True),
        )
        self._tab_scroller.add(self._tab_bar)

        self._tab_dot_area = Gtk.DrawingArea()
        self._tab_dot_area.set_size_request(-1, 5)
        self._tab_dot_area.connect("draw", self._on_draw_tab_dot)
        self._tab_dot_area.connect(
            "size-allocate",
            lambda *_a: self._sync_dot_to_active(snap=True),
        )

        self._panel_stack = Gtk.Stack()
        self._panel_stack.set_homogeneous(False)
        self._panel_stack.set_hhomogeneous(False)
        self._panel_stack.set_vhomogeneous(False)
        self._panel_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._panel_stack.set_transition_duration(120)

        self._expanded_box.pack_start(self._tab_scroller, False, False, 0)
        self._expanded_box.pack_start(self._tab_dot_area, False, False, 0)
        self._expanded_box.pack_start(self._panel_stack, True, True, 0)
        self._mode_stack.add_named(self._expanded_box, "expanded")

        outer_clip.add(self._mode_stack)
        win.add(outer_clip)
        win.show_all()
        self._win = win

    def _make_badge_box(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        box.set_valign(Gtk.Align.CENTER)
        box.set_no_show_all(True)
        icon = Gtk.Image()
        icon.set_pixel_size(11)
        icon.show()
        lbl = Gtk.Label()
        lbl.get_style_context().add_class("pq-badge-pill")
        lbl.show()
        box.pack_start(icon, False, False, 0)
        box.pack_start(lbl, False, False, 0)
        box._pq_icon = icon  # type: ignore[attr-defined]
        box._pq_label = lbl  # type: ignore[attr-defined]
        return box

    def _connect_display_signals(self) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            display.connect("monitor-added", lambda *_a: self._refresh_monitors())
            display.connect("monitor-removed", lambda *_a: self._refresh_monitors())
        try:
            self._signal_sources.append(
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_sig)
            )
            self._signal_sources.append(
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_sig)
            )
        except Exception:  # noqa: BLE001
            pass

    def _on_sig(self) -> bool:
        self.quit()
        return False

    def _refresh_monitors(self) -> None:
        self._monitors = _enumerate_monitors()
        self._monitor = _pick_monitor(self.config, self._monitors, _pointer_position())
        self._last_geom = None
        self._apply_window_geometry(
            max(1, int(round(self._anim_w.pos))),
            max(1, int(round(self._anim_h.pos))),
        )

    # --- Theme CSS ---

    def _apply_theme_css(self) -> None:
        theme = self.config.active_theme()
        accent = theme.accent
        text = theme.text
        subtext = theme.subtext
        scale = self.config.island.clock_scale()
        time_px = 12.5 * scale
        day_px = 11.5 * scale
        pill_on = config_mod.Rgba(text.r, text.g, text.b, 0x22)
        pill_hover = config_mod.Rgba(text.r, text.g, text.b, 0x12)
        bar_bg = config_mod.Rgba(text.r, text.g, text.b, 0x20)

        css = f"""
        window {{
            background-color: transparent;
        }}
        scrolledwindow.pq-clear,
        scrolledwindow.pq-clear > viewport {{
            background-color: transparent;
            background-image: none;
            border: none;
        }}
        #pq-idle-time {{
            color: {text.to_css()};
            font-size: {time_px:.1f}px;
            font-weight: 600;
        }}
        #pq-idle-day {{
            color: {subtext.to_css()};
            font-size: {day_px:.1f}px;
            font-weight: 500;
        }}
        #pq-countdown {{
            color: {accent.to_css()};
            font-size: 11.5px;
            font-weight: 700;
            font-family: monospace;
        }}
        #pq-live-primary {{
            color: {text.to_css()};
            font-size: 12px;
            font-weight: 600;
        }}
        #pq-live-secondary {{
            color: {subtext.to_css()};
            font-size: 10.5px;
        }}
        #pq-popup-title {{
            color: {text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        #pq-popup-body {{
            color: {subtext.to_css()};
            font-size: 11.5px;
        }}
        #pq-popup-bar trough {{
            background-color: {bar_bg.to_css()};
            border-radius: 3px;
            min-height: 5px;
        }}
        #pq-popup-bar progress {{
            background-color: {accent.to_css()};
            border-radius: 3px;
            min-height: 5px;
        }}
        .pq-badge-pill {{
            background-color: {accent.to_css()};
            color: {_contrast_ink(accent)};
            border-radius: 7px;
            padding: 0 5px;
            font-size: 10px;
            font-weight: 700;
            min-height: 13px;
        }}
        .pq-tab-btn {{
            background-image: none;
            background-color: transparent;
            color: {subtext.to_css()};
            border: none;
            border-radius: 11px;
            padding: 2px 9px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 22px;
        }}
        .pq-tab-btn:hover {{
            background-color: {pill_hover.to_css()};
            color: {text.to_css()};
        }}
        .pq-tab-btn-active {{
            background-color: {pill_on.to_css()};
            color: {text.to_css()};
        }}
        .pq-title {{
            color: {text.to_css()};
            font-size: 14px;
            font-weight: 600;
        }}
        .pq-subtext {{
            color: {subtext.to_css()};
            font-size: 12px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("app CSS load failed: %s", exc)
        self._badge_css_sig = None
        self._refresh_strip_extras()

    def _apply_badge_colour(self, colour: config_mod.Rgba) -> None:
        sig = (colour.r, colour.g, colour.b, colour.a)
        if sig == self._badge_css_sig:
            return
        self._badge_css_sig = sig
        css = f"""
        .pq-badge-pill {{
            background-color: {colour.to_css()};
            color: {_contrast_ink(colour)};
        }}
        """
        try:
            self._badge_css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("badge CSS load failed: %s", exc)

    # --- Tabs, panel switching & synced sliding indicator dot ---

    def _rebuild_tabs(self) -> None:
        for child in self._tab_bar.get_children():
            self._tab_bar.remove(child)
        for child in self._panel_stack.get_children():
            self._panel_stack.remove(child)

        self._tab_buttons.clear()
        self._dot_ready = False
        self._dot_visible = False
        for idx, panel in enumerate(self._panels):
            btn = Gtk.Button(label=panel.title)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-tab-btn")
            if idx == self._active:
                btn.get_style_context().add_class("pq-tab-btn-active")
            btn.connect("clicked", lambda _b, i=idx: self._select_tab(i))
            self._tab_bar.pack_start(btn, False, False, 0)
            self._tab_buttons.append(btn)

            widget = panel.get_widget()
            self._panel_stack.add_named(widget, panel.panel_id.value)

        self._tab_bar.show_all()
        if 0 <= self._active < len(self._panels):
            self._panel_stack.set_visible_child_name(
                self._panels[self._active].panel_id.value
            )
        GLib.idle_add(lambda: (self._sync_dot_to_active(snap=True), False)[1])

    def _measure_active_dot_x(self) -> tuple[Optional[float], bool]:
        if not (0 <= self._active < len(self._tab_buttons)):
            return (None, False)
        btn = self._tab_buttons[self._active]
        alloc = btn.get_allocation()
        area_w = self._tab_dot_area.get_allocated_width()
        if alloc.width <= 1 or area_w <= 1:
            return (None, False)
        coords = btn.translate_coordinates(self._tab_dot_area, alloc.width // 2, 0)
        if coords is None:
            return (None, False)
        cx = float(coords[0])
        visible = 2.0 <= cx <= (area_w - 2.0)
        return (cx, visible)

    def _sync_dot_to_active(self, *, snap: bool) -> None:
        if not self.is_open:
            return
        tx, visible = self._measure_active_dot_x()
        if tx is None:
            return
        self._dot_target_x = tx
        self._dot_visible = visible
        if snap or not self._dot_ready or not _animations_enabled():
            self._dot_x.snap(tx)
            self._dot_ready = True
            self._tab_dot_area.queue_draw()
            return
        self._last_frame_s = time.monotonic()
        if self._anim_timer is None:
            self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _on_tab_scroll_changed(self, _adj: Gtk.Adjustment) -> None:
        self._sync_dot_to_active(snap=True)

    def _on_tab_bar_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        adj = self._tab_scroller.get_hadjustment()
        if adj is None:
            return False
        delta = 0.0
        if event.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            delta = -TAB_SCROLL_STEP_PX
        elif event.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            delta = TAB_SCROLL_STEP_PX
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = event.get_scroll_deltas()
            if ok:
                primary = dx if abs(dx) > abs(dy) else dy
                delta = primary * TAB_SCROLL_STEP_PX
        if delta == 0.0:
            return False
        limit = max(0.0, adj.get_upper() - adj.get_page_size())
        adj.set_value(max(0.0, min(limit, adj.get_value() + delta)))
        return True

    def _ensure_active_tab_visible(self) -> bool:
        if not self.is_open or not (0 <= self._active < len(self._tab_buttons)):
            return False
        btn = self._tab_buttons[self._active]
        adj = self._tab_scroller.get_hadjustment()
        if adj is not None:
            coords = btn.translate_coordinates(self._tab_bar, 0, 0)
            bw = btn.get_allocated_width()
            if coords is not None and bw > 0:
                bx = float(coords[0])
                adj.clamp_page(bx, bx + float(bw))
        self._sync_dot_to_active(snap=not self._dot_ready)
        return False

    def _on_draw_tab_dot(self, _widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        if not self._dot_ready or not self._dot_visible or not self.is_open:
            return False
        accent = self.config.active_theme().accent
        cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.95)
        cr.arc(self._dot_x.pos, 2.5, 2.0, 0.0, math.tau)
        cr.fill()
        return False

    def _select_tab(self, index: int) -> None:
        if not (0 <= index < len(self._panels)):
            return
        if index == self._active:
            return
        if self.is_open:
            self._panels[self._active].on_close()
        self._active = index
        for idx, btn in enumerate(self._tab_buttons):
            ctx = btn.get_style_context()
            if idx == index:
                ctx.add_class("pq-tab-btn-active")
            else:
                ctx.remove_class("pq-tab-btn-active")
        self._panel_stack.set_visible_child_name(self._panels[index].panel_id.value)
        if self.is_open:
            self._panels[index].on_open()
            GLib.idle_add(self._ensure_active_tab_visible)
            self._sync_dot_to_active(snap=False)

    # --- Sizing, spring morphing & Cairo backdrop ---

    def _is_live(self) -> bool:
        return self._live_info is not None and self._live_info.playing

    def _live_shows_title(self) -> bool:
        if not self._is_live() or self._live_info is None:
            return False
        has_lyric = self.config.music.closed_lyrics and bool(self._live_info.lyric)
        return bool(self.config.island.music_title or has_lyric)

    def _is_hidden_idle(self) -> bool:
        return (
            not self.is_open
            and not self._size.is_popup()
            and not self._is_live()
            and self.config.island.idle is config_mod.Idle.HIDDEN
            and self._collect_countdown() is None
            and self._collect_strip_indicator() is None
            and self._presence is not Presence.FULLSCREEN_CLOCK
        )

    def _rest_size(self) -> layout.SizeClass:
        cfg = self.config.island
        if self._presence is Presence.FULLSCREEN_CLOCK:
            return layout.SizeClass.IDLE
        if (
            self.config.music.pin_closed_lyrics
            and self._live_info is not None
            and self._live_info.playing
            and self._live_info.lyric
        ):
            return layout.SizeClass.MUSIC
        if self._presence is Presence.SLIM:
            return layout.SizeClass.SLIM
        if self._is_live():
            if cfg.music_line:
                return layout.SizeClass.SLIM
            return layout.SizeClass.MUSIC if self._live_shows_title() else layout.SizeClass.COLLAPSED
        if cfg.idle is config_mod.Idle.LINE:
            return layout.SizeClass.SLIM
        if cfg.idle is config_mod.Idle.CLOCK:
            return layout.SizeClass.IDLE
        return layout.SizeClass.COLLAPSED

    def _apply_idle_visibility(self) -> None:
        if self._presence is Presence.HIDDEN and not self.is_open:
            self._win.hide()
            return
        if self._is_hidden_idle():
            if self.config.island.open_on is config_mod.OpenOn.CLICK:
                self._win.hide()
            else:
                if not self._win.get_visible():
                    self._win.show()
                self._win.queue_draw()
            return
        if not self._win.get_visible():
            self._win.show()

    def _target_metrics(self, size: layout.SizeClass) -> tuple[float, float, float]:
        cfg = self.config.island
        hanging = cfg.shape is config_mod.Shape.HANGING
        ear = NOTCH_EAR_PX if hanging else 0.0
        if self._is_hidden_idle() and size is layout.SizeClass.COLLAPSED:
            return (cfg.collapsed_w, float(HIDDEN_CATCH_PX), 0.0)
        if size is layout.SizeClass.SLIM:
            return (cfg.slim_w, cfg.slim_h, cfg.slim_h / 2.0)
        if size is layout.SizeClass.EXPANDED:
            return (cfg.expanded_w + 2.0 * ear, cfg.expanded_h, cfg.radius_expanded)
        if size is layout.SizeClass.POPUP:
            return (340.0 + 2.0 * ear, 60.0, 22.0)
        if size is layout.SizeClass.LEVEL:
            return (260.0 + 2.0 * ear, 46.0, 20.0)
        if size is layout.SizeClass.MUSIC:
            return (max(cfg.collapsed_w, 290.0) + 2.0 * ear, max(cfg.collapsed_h, 40.0), 19.0)
        if size is layout.SizeClass.COLLAPSED and self._is_live():
            base_w = max(cfg.collapsed_w, 130.0)
            if self.config.music.clock:
                base_w = max(base_w, 180.0)
            return (base_w + 2.0 * ear, max(cfg.collapsed_h, 36.0), cfg.radius_collapsed)
        return (cfg.collapsed_w + 2.0 * ear, cfg.collapsed_h, cfg.radius_collapsed)

    def _sync_live_widgets(self) -> None:
        show_text = self._size is layout.SizeClass.MUSIC
        self._live_text_col.set_visible(show_text)
        self._live_clock.set_visible(bool(self.config.music.clock))

    def _transition_to(self, size: layout.SizeClass, *, animate: bool) -> None:
        self._size = size
        tw, th, tr = self._target_metrics(size)
        self._target_w, self._target_h, self._target_r = tw, th, tr

        if size is layout.SizeClass.SLIM:
            self._mode_stack.set_visible_child_name("slim")
        elif size is layout.SizeClass.EXPANDED:
            self._mode_stack.set_visible_child_name("expanded")
        elif size is layout.SizeClass.MUSIC or (
            size is layout.SizeClass.COLLAPSED and self._is_live()
        ):
            self._sync_live_widgets()
            self._refresh_strip_extras()
            self._mode_stack.set_visible_child_name("live")
        elif size.is_popup():
            self._mode_stack.set_visible_child_name("popup")
        elif size is layout.SizeClass.COLLAPSED:
            self._refresh_strip_extras()
            self._mode_stack.set_visible_child_name("pill")
        else:
            self._refresh_clock()
            self._mode_stack.set_visible_child_name("idle")

        if not animate or not _animations_enabled():
            self._anim_w.snap(tw)
            self._anim_h.snap(th)
            self._anim_r.snap(tr)
            self._apply_window_geometry(max(1, int(round(tw))), max(1, int(round(th))))
            self._win.queue_draw()
            return

        self._last_frame_s = time.monotonic()
        if self._anim_timer is None:
            self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _on_anim_tick(self) -> bool:
        if self._shutting_down:
            self._anim_timer = None
            return False
        now = time.monotonic()
        dt = (now - self._last_frame_s) if self._last_frame_s is not None else 0.016
        self._last_frame_s = now
        omega = OMEGA_POPUP if self._size.is_popup() else OMEGA_MORPH

        prev_w, prev_h, prev_r = self._anim_w.pos, self._anim_h.pos, self._anim_r.pos
        mw = self._anim_w.step(self._target_w, omega=omega, dt=dt)
        mh = self._anim_h.step(self._target_h, omega=omega, dt=dt)
        mr = self._anim_r.step(self._target_r, omega=omega, dt=dt)
        geom_changed = (
            mw
            or mh
            or mr
            or self._anim_w.pos != prev_w
            or self._anim_h.pos != prev_h
            or self._anim_r.pos != prev_r
        )
        if geom_changed:
            self._apply_window_geometry(
                max(1, int(round(self._anim_w.pos))),
                max(1, int(round(self._anim_h.pos))),
            )
            self._win.queue_draw()

        md = False
        if self._dot_ready and self.is_open:
            if geom_changed:
                self._sync_dot_to_active(snap=True)
            else:
                prev_dx = self._dot_x.pos
                md = self._dot_x.step(self._dot_target_x, omega=OMEGA_DOT, dt=dt)
                if md or self._dot_x.pos != prev_dx:
                    self._tab_dot_area.queue_draw()

        if not (mw or mh or mr or md):
            self._anim_timer = None
            return False
        return True

    def _apply_window_geometry(self, w: int, h: int) -> None:
        mon = self._monitor.rect
        hanging = self.config.island.shape is config_mod.Shape.HANGING
        top_y = (
            mon.top
            if hanging
            else (mon.top + int(round(self.config.island.top_offset)))
        )
        x = mon.left + (mon.width - w) // 2
        geom = (x, top_y, w, h)
        if geom == self._last_geom:
            return
        self._last_geom = geom
        self._win.resize(w, h)
        self._win.move(x, top_y)

    def _on_window_draw(self, widget: Gtk.Widget, cr: cairo.Context) -> bool:
        if self._is_hidden_idle():
            cr.save()
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.restore()
            return False

        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        base_theme = self.config.active_theme()
        theme = (
            solid_of(base_theme)
            if solid_closed(self.config.island.solid, self._size)
            else base_theme
        )
        hanging = self.config.island.shape is config_mod.Shape.HANGING
        slim = self._size is layout.SizeClass.SLIM
        music_tint = (
            self._live_info.color
            if (self.config.music.tint and self._live_info is not None and not self.is_open)
            else None
        )
        paint_island_backdrop(
            cr,
            w,
            h,
            self._anim_r.pos,
            theme.tint,
            theme.accent,
            theme.text,
            hanging=hanging,
            ear=NOTCH_EAR_PX if hanging else 0.0,
            music_tint=music_tint,
            slim=slim,
        )
        return False

    def _on_draw_live_art(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        if aw <= 1.0 or ah <= 1.0:
            return False
        if self._live_art_pb is not None:
            pw = float(self._live_art_pb.get_width())
            ph = float(self._live_art_pb.get_height())
            if pw > 0.0 and ph > 0.0:
                scale = max(aw / pw, ah / ph)
                dw, dh = pw * scale, ph * scale
                cr.save()
                _rounded_rect(cr, 0.0, 0.0, aw, ah, 5.5)
                cr.clip()
                cr.translate((aw - dw) / 2.0, (ah - dh) / 2.0)
                cr.scale(scale, scale)
                Gdk.cairo_set_source_pixbuf(cr, self._live_art_pb, 0.0, 0.0)
                cr.paint()
                cr.restore()
                return False

        accent = self.config.active_theme().accent
        _rounded_rect(cr, 0.0, 0.0, aw, ah, 5.5)
        cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.28)
        cr.fill()
        cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.95)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.0)
        ext = cr.text_extents("♪")
        cr.move_to(
            (aw - ext.x_advance) / 2.0 - ext.x_bearing,
            (ah - ext.height) / 2.0 - ext.y_bearing,
        )
        cr.show_text("♪")
        return False

    def _on_draw_equalizer(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        playing = self._is_live()
        colour = (
            self._live_info.color
            if (self._live_info is not None and self.config.music.tint)
            else self.config.active_theme().accent
        )
        paint_equalizer_bars(cr, w, h, self._eq_phase, playing, colour)
        return False

    # --- Live music & popups ---

    def _update_live_info(self, info: Any) -> None:
        if info is None or not isinstance(info, LiveInfo):
            self._live_info = None
            self._live_art_path = None
            self._live_art_pb = None
            self._stop_eq_timer()
            if not self.is_open and not self._size.is_popup():
                self._transition_to(self._rest_size(), animate=True)
                self._apply_idle_visibility()
            return

        self._live_info = info
        if self.config.music.closed_lyrics and info.lyric:
            self._live_primary.set_text(info.lyric)
            self._live_secondary.set_text(info.title)
        else:
            self._live_primary.set_text(info.title or "Playing")
            self._live_secondary.set_text(info.artist)

        if info.art_path != self._live_art_path:
            self._live_art_path = info.art_path
            self._live_art_pb = None
            if info.art_path and os.path.isfile(info.art_path):
                try:
                    self._live_art_pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        info.art_path, 44, 44, True
                    )
                except GLib.Error:
                    self._live_art_pb = None
            self._live_art_area.queue_draw()

        if info.playing:
            self._start_eq_timer()
        else:
            self._stop_eq_timer()

        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)
            self._apply_idle_visibility()
        self._win.queue_draw()

    def _start_eq_timer(self) -> None:
        if (
            self._eq_timer is None
            and not self._shutting_down
            and not self._presence.blocks_island()
            and self._is_live()
        ):
            self._eq_timer = GLib.timeout_add(EQ_FRAME_MS, self._on_eq_tick)

    def _stop_eq_timer(self) -> None:
        if self._eq_timer is not None:
            GLib.source_remove(self._eq_timer)
            self._eq_timer = None

    def _on_eq_tick(self) -> bool:
        if (
            self._shutting_down
            or self._presence.blocks_island()
            or not self._is_live()
        ):
            self._eq_timer = None
            return False
        self._eq_phase += EQ_FRAME_MS / 1000.0
        if self._size is layout.SizeClass.MUSIC or (
            self._size is layout.SizeClass.COLLAPSED and self._is_live()
        ):
            self._eq_area.queue_draw()
        return True

    def _show_active_popup(self) -> None:
        now = _monotonic_ms()
        popup = self._popups.current_allowed(
            now,
            lambda p: (not self._popups_muted) or p.kind == "error",
        )
        self._active_popup = popup
        if popup is None:
            if not self.is_open:
                self._transition_to(self._rest_size(), animate=True)
                self._apply_idle_visibility()
                self._schedule_hover_expand()
            return

        self._cancel_hover_timer()
        if not self._win.get_visible():
            self._win.show()
        self._popup_icon.set_from_icon_name(popup.icon_name, Gtk.IconSize.LARGE_TOOLBAR)
        self._popup_title.set_text(popup.title)
        if popup.body:
            self._popup_body.set_text(popup.body)
            self._popup_body.show()
        else:
            self._popup_body.hide()
        if popup.level is not None:
            self._popup_bar.set_fraction(max(0.0, min(1.0, popup.level)))
            self._popup_bar.show()
        else:
            self._popup_bar.hide()

        self._transition_to(popup.size, animate=True)
        deadline = self._popups.deadline()
        if self._popup_timer is not None:
            GLib.source_remove(self._popup_timer)
            self._popup_timer = None
        if deadline is not None:
            wait = max(80, deadline - now + 20)
            self._popup_timer = GLib.timeout_add(wait, self._on_popup_expired)

    def _on_popup_expired(self) -> bool:
        self._popup_timer = None
        self._show_active_popup()
        return False

    # --- Clock, strip indicators & live countdown ---

    def _collect_strip_indicator(self) -> Optional[StripIndicator]:
        for panel in self._panels:
            fn = getattr(panel, "strip_indicator", None)
            if callable(fn):
                try:
                    ind = fn()
                except Exception:  # noqa: BLE001
                    ind = None
                if ind is not None and (ind.badge or ind.icon_name):
                    return ind
        return None

    def _collect_countdown(self) -> Optional[str]:
        for panel in self._panels:
            fn = getattr(panel, "countdown", None)
            if callable(fn):
                try:
                    val = fn()
                except Exception:  # noqa: BLE001
                    val = None
                if isinstance(val, str) and val:
                    return val
        return None

    def _refresh_strip_extras(self) -> None:
        ind = self._collect_strip_indicator()
        if ind is not None and ind.color is not None:
            self._apply_badge_colour(ind.color)
        else:
            self._apply_badge_colour(self.config.active_theme().accent)

        for box in (self._idle_badge_box, self._live_badge_box, self._pill_badge_box):
            if ind is not None and (ind.badge or ind.icon_name):
                icon_w: Gtk.Image = box._pq_icon  # type: ignore[attr-defined]
                lbl_w: Gtk.Label = box._pq_label  # type: ignore[attr-defined]
                icon_w.set_from_icon_name(ind.icon_name, Gtk.IconSize.MENU)
                if ind.badge:
                    lbl_w.set_text(ind.badge)
                    lbl_w.show()
                else:
                    lbl_w.hide()
                box.show()
            else:
                box.hide()

        cd = self._collect_countdown()
        for cd_lbl in (self._idle_countdown, self._live_countdown, self._pill_countdown):
            if cd:
                cd_lbl.set_text(cd)
                cd_lbl.show()
            else:
                cd_lbl.hide()

        if cd and not self.is_open:
            self._ensure_countdown_timer()
        else:
            self._stop_countdown_timer()

    def _ensure_countdown_timer(self) -> None:
        if self._countdown_timer is None and not self._shutting_down:
            self._countdown_timer = GLib.timeout_add(COUNTDOWN_MS, self._on_countdown_tick)

    def _stop_countdown_timer(self) -> None:
        if self._countdown_timer is not None:
            GLib.source_remove(self._countdown_timer)
            self._countdown_timer = None

    def _on_countdown_tick(self) -> bool:
        if self._shutting_down or self.is_open:
            self._countdown_timer = None
            return False
        cd = self._collect_countdown()
        for cd_lbl in (self._idle_countdown, self._live_countdown, self._pill_countdown):
            if cd:
                cd_lbl.set_text(cd)
                cd_lbl.show()
            else:
                cd_lbl.hide()
        if not cd:
            self._countdown_timer = None
            self._apply_idle_visibility()
            return False
        return True

    def _refresh_clock(self) -> None:
        t_str, day_str = clock_texts(self.config.island.clock_date)
        self._idle_time.set_text(t_str)
        self._live_clock.set_text(t_str)
        if day_str:
            self._idle_day.set_text(day_str)
            self._idle_day.show()
        else:
            self._idle_day.hide()
        self._refresh_strip_extras()

    def _schedule_clock_tick(self) -> None:
        if self._clock_timer is not None:
            GLib.source_remove(self._clock_timer)
        self._refresh_clock()
        self._clock_timer = GLib.timeout_add(
            delay_to_next_minute_ms(),
            lambda: (self._schedule_clock_tick(), False)[1],
        )

    # --- Config retry, event-driven hover dwell, collapse & rest timers ---

    def _schedule_config_retry(self) -> None:
        if self._config_timer is None and not self._shutting_down:
            self._config_timer = GLib.timeout_add(CONFIG_RETRY_MS, self._on_config_retry)

    def _cancel_config_retry(self) -> None:
        if self._config_timer is not None:
            GLib.source_remove(self._config_timer)
            self._config_timer = None

    def _on_config_retry(self) -> bool:
        self._config_timer = None
        self.reload_config()
        return False

    def _holds_open(self) -> bool:
        if self._menu_open:
            return True
        if not self.is_open or not (0 <= self._active < len(self._panels)):
            return False
        return bool(self._panels[self._active].holds_open())

    def _cancel_hover_timer(self) -> None:
        if self._hover_timer is not None:
            GLib.source_remove(self._hover_timer)
            self._hover_timer = None

    def _schedule_hover_expand(self) -> None:
        self._cancel_hover_timer()
        if (
            self._shutting_down
            or self._paused
            or self._hover_blocked
            or self._presence.blocks_island()
            or self.config.island.open_on is not config_mod.OpenOn.HOVER
            or self.is_open
            or self._size.is_popup()
            or not self._pointer_inside
        ):
            return
        delay = max(1, int(self.config.island.hover_delay_ms))
        self._hover_timer = GLib.timeout_add(delay, self._on_hover_timer)

    def _on_hover_timer(self) -> bool:
        self._hover_timer = None
        if (
            self._shutting_down
            or self._paused
            or self._hover_blocked
            or self._presence.blocks_island()
            or self.config.island.open_on is not config_mod.OpenOn.HOVER
            or self.is_open
            or self._size.is_popup()
            or not self._pointer_inside
        ):
            return False
        self.expand()
        return False

    def _cancel_collapse_timer(self) -> None:
        if self._collapse_timer is not None:
            GLib.source_remove(self._collapse_timer)
            self._collapse_timer = None

    def _schedule_collapse(self) -> None:
        self._cancel_collapse_timer()
        delay = max(120, int(self.config.island.collapse_delay_ms))
        self._collapse_timer = GLib.timeout_add(delay, self._on_collapse_timer)

    def _on_collapse_timer(self) -> bool:
        self._collapse_timer = None
        if not self._pointer_inside and not self._holds_open():
            self.collapse()
        return False

    def _cancel_rest_timer(self) -> None:
        if self._rest_timer is not None:
            GLib.source_remove(self._rest_timer)
            self._rest_timer = None

    def _schedule_rest(self) -> None:
        self._cancel_rest_timer()
        self._rest_timer = GLib.timeout_add_seconds(
            REST_DELAY_SECONDS, self._on_rest_timer
        )

    def _on_rest_timer(self) -> bool:
        self._rest_timer = None
        if not self.is_open:
            for panel in self._panels:
                try:
                    panel.on_rest()
                except Exception:  # noqa: BLE001
                    pass
            gc.collect(1)
        return False

    # --- Context menu & input events ---

    def _open_config_file(self) -> None:
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not CONFIG_FILE.exists():
                CONFIG_FILE.write_text("", encoding="utf-8")
            Gio.AppInfo.launch_default_for_uri(CONFIG_FILE.as_uri(), None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not open config.toml: %s", exc)

    def _show_context_menu(self, event: Gdk.EventButton) -> None:
        menu = Gtk.Menu()
        toggle_item = Gtk.MenuItem(label="Collapse" if self.is_open else "Expand")
        toggle_item.connect("activate", lambda _w: self.toggle())
        menu.append(toggle_item)
        menu.append(Gtk.SeparatorMenuItem())

        cfg_item = Gtk.MenuItem(label="Open config.toml")
        cfg_item.connect("activate", lambda _w: self._open_config_file())
        menu.append(cfg_item)

        reload_item = Gtk.MenuItem(label="Reload config")
        reload_item.connect("activate", lambda _w: self.reload_config())
        menu.append(reload_item)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _w: self.quit())
        menu.append(quit_item)

        self._menu_open = True

        def _on_done(_m: Gtk.Menu) -> None:
            self._menu_open = False
            if self.is_open and not self._pointer_inside and not self._holds_open():
                self._schedule_collapse()

        menu.connect("deactivate", _on_done)
        menu.show_all()
        menu.popup_at_pointer(event)

    def _on_pointer_enter(self, _w: Gtk.Widget, _ev: Any) -> bool:
        was_inside = self._pointer_inside
        self._pointer_inside = True
        self._cancel_collapse_timer()
        if not was_inside and self._hover_timer is None:
            self._schedule_hover_expand()
        return False

    def _on_pointer_leave(self, _w: Gtk.Widget, ev: Any) -> bool:
        if ev.detail == Gdk.NotifyType.INFERIOR:
            return False
        self._pointer_inside = False
        self._hover_blocked = False
        self._dwell.reset()
        self._cancel_hover_timer()
        if self.is_open and not self._holds_open():
            self._schedule_collapse()
        return False

    def _on_button_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button == 3 and not self.is_open:
            self._show_context_menu(ev)
            return True
        if ev.button == 1 and not self.is_open:
            if self._size.is_popup() and self._active_popup is not None:
                target_tab = _popup_target_tab(self._active_popup)
                if target_tab is not None:
                    self.show_tab(target_tab, present=True)
                    return True
            self.expand(present=False)
            return True
        return False

    def _on_key_press(self, _w: Gtk.Widget, ev: Gdk.EventKey) -> bool:
        if ev.keyval == Gdk.KEY_Escape and self.is_open and not self._holds_open():
            self.collapse()
            return True
        return False


def run() -> None:
    """Instantiate and run the Pillqube GTK 3 main loop."""
    PillqubeApp()
    Gtk.main()
