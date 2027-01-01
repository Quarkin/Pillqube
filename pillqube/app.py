"""Main Pillqube application controller and GTK 3 floating/hanging island window."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import gc
import logging
import os
from pathlib import Path
import signal
import time
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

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
POLL_MS = 120
FRAME_MS = 16
EQ_FRAME_MS = 90
DEFAULT_POPUP_DURATION_MS = 1500
NOTCH_EAR_PX = 12.0


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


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
        icon = "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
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

    def current(self, now_ms: int) -> Optional[PopupKind]:
        while self._items and self._deadline_ms is not None and now_ms >= self._deadline_ms:
            self._items.pop(0)
            self._deadline_ms = (now_ms + self._items[0][1]) if self._items else None
        return self._items[0][0] if self._items else None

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
        self._monitors: list[MonitorInfo] = _enumerate_monitors()
        self._monitor: MonitorInfo = _pick_monitor(
            self.cfg.current, self._monitors, _pointer_position()
        )

        self._size: layout.SizeClass = layout.SizeClass.IDLE
        self._presence: Presence = Presence.NORMAL
        self._fullscreen = False
        self._maximized = False
        self._dwell = HoverDwell()
        self._paused = False
        self._shutting_down = False
        self._pointer_inside = False

        # Spring morphing & sliding tab dot state
        self._anim_w = Spring(self.cfg.current.island.collapsed_w)
        self._anim_h = Spring(self.cfg.current.island.collapsed_h)
        self._anim_r = Spring(self.cfg.current.island.radius_collapsed)
        self._dot_x = Spring(0.0)
        self._dot_target_x = 0.0
        self._dot_ready = False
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

        # Popups & panels
        self._popups = PopupQueue()
        self._waiting: list[PopupKind] = []
        self._panels: list[BasePanel] = arrange_panels(
            panel_ids(self.cfg.current), [], self
        )
        self._active = 0
        self._tab_buttons: list[Gtk.Button] = []

        # Timers
        self._poll_timer: Optional[int] = None
        self._collapse_timer: Optional[int] = None
        self._popup_timer: Optional[int] = None
        self._clock_timer: Optional[int] = None
        self._rest_timer: Optional[int] = None
        self._signal_sources: list[int] = []

        self._css_provider = Gtk.CssProvider()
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
        self._schedule_clock_tick()
        self._start_poll_timer()
        self._schedule_rest()

        if startup_err is not None:
            self.push_popup(PopupKind.error(str(startup_err)))

    # --- Public API used by panels and PlatformManager ---

    @property
    def config(self) -> config_mod.Config:
        return self.cfg.current

    @property
    def size(self) -> layout.SizeClass:
        return self._size

    @property
    def presence(self) -> Presence:
        return self._presence

    @property
    def is_open(self) -> bool:
        return self._size is layout.SizeClass.EXPANDED

    def expand(self) -> None:
        if self._paused or self._presence.blocks_island():
            return
        self._cancel_collapse_timer()
        self._cancel_rest_timer()
        self._transition_to(layout.SizeClass.EXPANDED, animate=True)
        if 0 <= self._active < len(self._panels):
            self._panels[self._active].on_open()
        self._sync_focus_mode()
        GLib.idle_add(lambda: (self._update_tab_dot_target(snap=not self._dot_ready), False)[1])

    def collapse(self) -> None:
        self._cancel_collapse_timer()
        if self._size is not layout.SizeClass.EXPANDED:
            return
        if 0 <= self._active < len(self._panels):
            self._panels[self._active].on_close()
        self._dwell.block_until_leave()
        self._transition_to(self._rest_size(), animate=True)
        self._sync_focus_mode()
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
            self.expand()

    def toggle_open(self) -> None:
        self.toggle()

    def show_tab(self, panel_id: PanelId) -> None:
        for idx, panel in enumerate(self._panels):
            if panel.panel_id is panel_id:
                self._select_tab(idx)
                self.expand()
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
        self._presence = new_presence
        if new_presence is Presence.HIDDEN and not self.is_open:
            self._win.hide()
            return
        if not self._win.get_visible():
            self._win.show_all()
        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)

    def push_popup(self, popup: PopupKind) -> None:
        if self._shutting_down:
            return
        if self.is_open or self._presence.blocks_island():
            if popup.can_wait():
                self._waiting.append(popup)
            return
        dur = self.config.popups.duration_ms or DEFAULT_POPUP_DURATION_MS
        self._popups.push(popup, _monotonic_ms(), dur)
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
        if event_name == "notifications_updated":
            self._refresh_strip_badges()

    def reload_config(self) -> None:
        cfg, cfg_text, err = _load_config(CONFIG_FILE)
        if err is not None:
            self.push_popup(PopupKind.error(str(err)))
            return
        self._config_text = cfg_text
        self.cfg.reload(cfg_text or "")
        new_ids = panel_ids(self.config)
        self._panels = arrange_panels(new_ids, self._panels, self)
        self._active = min(self._active, max(0, len(self._panels) - 1))
        self._apply_theme_css()
        self._rebuild_tabs()
        self.emit_event("config_changed", None)
        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)
        self._win.queue_draw()

    def quit(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._watcher.stop()
        for timer_id in (
            self._poll_timer,
            self._collapse_timer,
            self._popup_timer,
            self._clock_timer,
            self._rest_timer,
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
        win.set_resizable(False)
        win.set_accept_focus(False)
        win.set_app_paintable(True)

        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            win.set_visual(visual)

        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        win.connect("draw", self._on_window_draw)
        win.connect("destroy", lambda _w: self.quit())
        win.connect("enter-notify-event", self._on_pointer_enter)
        win.connect("leave-notify-event", self._on_pointer_leave)
        win.connect("button-press-event", self._on_button_press)
        win.add_events(
            Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
        )

        self._shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._shell.set_hexpand(True)
        self._shell.set_vexpand(True)

        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._mode_stack.set_transition_duration(110)
        self._shell.pack_start(self._mode_stack, True, True, 0)

        # 1. Slim line
        self._slim_box = Gtk.Box()
        self._mode_stack.add_named(self._slim_box, "slim")

        # 2. Idle clock
        self._idle_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._idle_box.set_halign(Gtk.Align.CENTER)
        self._idle_box.set_valign(Gtk.Align.CENTER)
        self._idle_time = Gtk.Label()
        self._idle_time.set_name("pq-idle-time")
        self._idle_day = Gtk.Label()
        self._idle_day.set_name("pq-idle-day")
        self._idle_badge = Gtk.Label()
        self._idle_badge.set_name("pq-badge")
        self._idle_badge.set_no_show_all(True)
        self._idle_box.pack_start(self._idle_time, False, False, 0)
        self._idle_box.pack_start(self._idle_day, False, False, 0)
        self._idle_box.pack_start(self._idle_badge, False, False, 0)
        self._mode_stack.add_named(self._idle_box, "idle")

        # 3. Closed live music pill (art + lyric/title + clock + badge + animated equaliser)
        self._live_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._live_box.set_valign(Gtk.Align.CENTER)
        self._live_box.set_margin_start(14)
        self._live_box.set_margin_end(14)

        self._live_art = Gtk.Image.new_from_icon_name(
            "audio-x-generic-symbolic", Gtk.IconSize.MENU
        )
        self._live_art.set_pixel_size(22)

        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        text_col.set_valign(Gtk.Align.CENTER)
        self._live_primary = Gtk.Label()
        self._live_primary.set_name("pq-live-primary")
        self._live_primary.set_xalign(0.0)
        self._live_primary.set_ellipsize(Pango.EllipsizeMode.END)
        self._live_secondary = Gtk.Label()
        self._live_secondary.set_name("pq-live-secondary")
        self._live_secondary.set_xalign(0.0)
        self._live_secondary.set_ellipsize(Pango.EllipsizeMode.END)
        text_col.pack_start(self._live_primary, False, False, 0)
        text_col.pack_start(self._live_secondary, False, False, 0)

        self._live_clock = Gtk.Label()
        self._live_clock.set_name("pq-idle-time")
        self._live_badge = Gtk.Label()
        self._live_badge.set_name("pq-badge")
        self._live_badge.set_no_show_all(True)

        self._eq_area = Gtk.DrawingArea()
        self._eq_area.set_size_request(20, 18)
        self._eq_area.set_valign(Gtk.Align.CENTER)
        self._eq_area.connect("draw", self._on_draw_equalizer)

        self._live_box.pack_start(self._live_art, False, False, 0)
        self._live_box.pack_start(text_col, True, True, 0)
        self._live_box.pack_start(self._live_clock, False, False, 0)
        self._live_box.pack_start(self._live_badge, False, False, 0)
        self._live_box.pack_end(self._eq_area, False, False, 0)
        self._mode_stack.add_named(self._live_box, "live")

        # 4. Popup view (level bar or two-line notification)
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

        # 5. Expanded tabbed shell with sliding active tab dot
        self._expanded_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._expanded_box.set_margin_start(18)
        self._expanded_box.set_margin_end(18)
        self._expanded_box.set_margin_top(10)
        self._expanded_box.set_margin_bottom(12)

        tab_scroller = Gtk.ScrolledWindow()
        tab_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        tab_scroller.set_overlay_scrolling(True)
        self._tab_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._tab_bar.set_halign(Gtk.Align.CENTER)
        tab_scroller.add(self._tab_bar)

        self._tab_dot_area = Gtk.DrawingArea()
        self._tab_dot_area.set_size_request(-1, 5)
        self._tab_dot_area.connect("draw", self._on_draw_tab_dot)

        self._panel_stack = Gtk.Stack()
        self._panel_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._panel_stack.set_transition_duration(120)

        self._expanded_box.pack_start(tab_scroller, False, False, 0)
        self._expanded_box.pack_start(self._tab_dot_area, False, False, 0)
        self._expanded_box.pack_start(self._panel_stack, True, True, 0)
        self._mode_stack.add_named(self._expanded_box, "expanded")

        win.add(self._shell)
        win.show_all()
        self._win = win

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
        self._apply_window_geometry(
            int(round(self._anim_w.pos)), int(round(self._anim_h.pos))
        )

    # --- Theme CSS ---

    def _apply_theme_css(self) -> None:
        theme = self.config.active_theme()
        accent = theme.accent
        text = theme.text
        subtext = theme.subtext
        pill_on = config_mod.Rgba(text.r, text.g, text.b, 0x22)
        pill_hover = config_mod.Rgba(text.r, text.g, text.b, 0x12)
        bar_bg = config_mod.Rgba(text.r, text.g, text.b, 0x20)

        css = f"""
        window {{
            background-color: transparent;
        }}
        #pq-idle-time {{
            color: {text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        #pq-idle-day {{
            color: {subtext.to_css()};
            font-size: 11.5px;
            font-weight: 500;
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
        #pq-badge {{
            background-color: {accent.to_css()};
            color: #101012;
            border-radius: 7px;
            padding: 0 5px;
            font-size: 10px;
            font-weight: 700;
            min-height: 14px;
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

    # --- Tabs, panel switching & sliding indicator dot ---

    def _rebuild_tabs(self) -> None:
        for child in self._tab_bar.get_children():
            self._tab_bar.remove(child)
        for child in self._panel_stack.get_children():
            self._panel_stack.remove(child)

        self._tab_buttons.clear()
        self._dot_ready = False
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
        GLib.idle_add(lambda: (self._update_tab_dot_target(snap=True), False)[1])

    def _update_tab_dot_target(self, *, snap: bool = False) -> None:
        if not (0 <= self._active < len(self._tab_buttons)):
            return
        btn = self._tab_buttons[self._active]
        alloc = btn.get_allocation()
        if alloc.width <= 1:
            return
        coords = btn.translate_coordinates(self._tab_dot_area, alloc.width // 2, 0)
        if coords is None:
            return
        tx = float(coords[0])
        self._dot_target_x = tx
        if snap or not self._dot_ready or not _animations_enabled():
            self._dot_x.snap(tx)
            self._dot_ready = True
            self._tab_dot_area.queue_draw()
            return
        self._last_frame_s = time.monotonic()
        if self._anim_timer is None:
            self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _on_draw_tab_dot(self, _widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        if not self._dot_ready or not self.is_open:
            return False
        accent = self.config.active_theme().accent
        cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.95)
        cr.arc(self._dot_x.pos, 2.5, 2.0, 0.0, 6.283185307179586)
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
        self._update_tab_dot_target(snap=False)

    # --- Sizing, spring morphing & Cairo backdrop ---

    def _rest_size(self) -> layout.SizeClass:
        cfg = self.config.island
        if self._presence is Presence.FULLSCREEN_CLOCK:
            return layout.SizeClass.IDLE
        if self._presence is Presence.SLIM:
            return layout.SizeClass.SLIM
        if self._live_info is not None and self._live_info.playing:
            if cfg.music_line:
                return layout.SizeClass.SLIM
            return layout.SizeClass.MUSIC
        if cfg.idle is config_mod.Idle.LINE:
            return layout.SizeClass.SLIM
        if cfg.idle is config_mod.Idle.CLOCK:
            return layout.SizeClass.IDLE
        return layout.SizeClass.COLLAPSED

    def _target_metrics(self, size: layout.SizeClass) -> tuple[float, float, float]:
        cfg = self.config.island
        hanging = cfg.shape is config_mod.Shape.HANGING
        ear = NOTCH_EAR_PX if hanging else 0.0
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
        return (cfg.collapsed_w + 2.0 * ear, cfg.collapsed_h, cfg.radius_collapsed)

    def _transition_to(self, size: layout.SizeClass, *, animate: bool) -> None:
        self._size = size
        tw, th, tr = self._target_metrics(size)
        self._target_w, self._target_h, self._target_r = tw, th, tr

        if size is layout.SizeClass.SLIM:
            self._mode_stack.set_visible_child_name("slim")
        elif size is layout.SizeClass.EXPANDED:
            self._mode_stack.set_visible_child_name("expanded")
        elif size is layout.SizeClass.MUSIC:
            self._mode_stack.set_visible_child_name("live")
        elif size.is_popup():
            self._mode_stack.set_visible_child_name("popup")
        else:
            self._refresh_clock()
            self._mode_stack.set_visible_child_name("idle")

        if not animate or not _animations_enabled():
            self._anim_w.snap(tw)
            self._anim_h.snap(th)
            self._anim_r.snap(tr)
            self._apply_window_geometry(int(round(tw)), int(round(th)))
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

        mw = self._anim_w.step(self._target_w, omega=omega, dt=dt)
        mh = self._anim_h.step(self._target_h, omega=omega, dt=dt)
        mr = self._anim_r.step(self._target_r, omega=omega, dt=dt)
        md = False
        if self._dot_ready:
            md = self._dot_x.step(self._dot_target_x, omega=OMEGA_DOT, dt=dt)
            if md:
                self._tab_dot_area.queue_draw()

        if mw or mh or mr:
            self._apply_window_geometry(
                max(1, int(round(self._anim_w.pos))),
                max(1, int(round(self._anim_h.pos))),
            )
            self._win.queue_draw()

        if not (mw or mh or mr or md):
            self._anim_timer = None
            return False
        return True

    def _apply_window_geometry(self, w: int, h: int) -> None:
        mon = self._monitor.rect
        hanging = self.config.island.shape is config_mod.Shape.HANGING
        top_y = mon.top if hanging else (mon.top + int(round(self.config.island.top_offset)))
        x = mon.left + (mon.width - w) // 2
        self._win.resize(w, h)
        self._win.move(x, top_y)

    def _on_window_draw(self, widget: Gtk.Widget, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        theme = self.config.active_theme()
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

    def _on_draw_equalizer(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        playing = self._live_info is not None and self._live_info.playing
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
            self._stop_eq_timer()
            if not self.is_open and not self._size.is_popup():
                self._transition_to(self._rest_size(), animate=True)
            return

        self._live_info = info
        if info.lyric:
            self._live_primary.set_text(info.lyric)
            self._live_secondary.set_text(info.title)
        else:
            self._live_primary.set_text(info.title or "Playing")
            self._live_secondary.set_text(info.artist)

        if info.art_path != self._live_art_path:
            self._live_art_path = info.art_path
            if info.art_path and os.path.isfile(info.art_path):
                try:
                    self._live_art_pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        info.art_path, 22, 22, True
                    )
                    self._live_art.set_from_pixbuf(self._live_art_pb)
                except GLib.Error:
                    self._live_art.set_from_icon_name(
                        "audio-x-generic-symbolic", Gtk.IconSize.MENU
                    )
            else:
                self._live_art.set_from_icon_name(
                    "audio-x-generic-symbolic", Gtk.IconSize.MENU
                )

        if info.playing:
            self._start_eq_timer()
        else:
            self._stop_eq_timer()

        if not self.is_open and not self._size.is_popup():
            self._transition_to(self._rest_size(), animate=True)
        self._win.queue_draw()

    def _start_eq_timer(self) -> None:
        if self._eq_timer is None and not self._shutting_down:
            self._eq_timer = GLib.timeout_add(EQ_FRAME_MS, self._on_eq_tick)

    def _stop_eq_timer(self) -> None:
        if self._eq_timer is not None:
            GLib.source_remove(self._eq_timer)
            self._eq_timer = None

    def _on_eq_tick(self) -> bool:
        if self._shutting_down or self._live_info is None or not self._live_info.playing:
            self._eq_timer = None
            return False
        self._eq_phase += EQ_FRAME_MS / 1000.0
        if self._size is layout.SizeClass.MUSIC:
            self._eq_area.queue_draw()
        return True

    def _show_active_popup(self) -> None:
        now = _monotonic_ms()
        popup = self._popups.current(now)
        if popup is None:
            if not self.is_open:
                self._transition_to(self._rest_size(), animate=True)
            return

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

    # --- Clock, badges & idle timers ---

    def _refresh_clock(self) -> None:
        t_str, day_str = clock_texts(self.config.island.clock_date)
        self._idle_time.set_text(t_str)
        self._live_clock.set_text(t_str)
        if day_str:
            self._idle_day.set_text(day_str)
            self._idle_day.show()
        else:
            self._idle_day.hide()
        self._refresh_strip_badges()

    def _refresh_strip_badges(self) -> None:
        badge_text: Optional[str] = None
        for panel in self._panels:
            ind = getattr(panel, "strip_indicator", None)
            if callable(ind):
                res = ind()
                if res is not None and res.badge:
                    badge_text = res.badge
                    break
        for lbl in (self._idle_badge, self._live_badge):
            if badge_text:
                lbl.set_text(badge_text)
                lbl.show()
            else:
                lbl.hide()

    def _schedule_clock_tick(self) -> None:
        if self._clock_timer is not None:
            GLib.source_remove(self._clock_timer)
        self._refresh_clock()
        self._clock_timer = GLib.timeout_add(
            delay_to_next_minute_ms(),
            lambda: (self._schedule_clock_tick(), False)[1],
        )

    def _sync_focus_mode(self) -> None:
        self._win.set_accept_focus(self.is_open)

    def _holds_open(self) -> bool:
        if not self.is_open or not (0 <= self._active < len(self._panels)):
            return False
        return bool(self._panels[self._active].holds_open())

    def _start_poll_timer(self) -> None:
        if self._poll_timer is None:
            self._poll_timer = GLib.timeout_add(POLL_MS, self._on_poll)

    def _on_poll(self) -> bool:
        if self._shutting_down:
            return False
        if (
            self.config.island.open_on is config_mod.OpenOn.HOVER
            and not self.is_open
            and not self._size.is_popup()
            and self._dwell.update(
                self._pointer_inside, _monotonic_ms(), self.config.island.hover_delay_ms
            )
        ):
            self.expand()
        return True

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
            gc.collect()
        return False

    # --- Pointer events ---

    def _on_pointer_enter(self, _w: Gtk.Widget, _ev: Any) -> bool:
        self._pointer_inside = True
        self._cancel_collapse_timer()
        return False

    def _on_pointer_leave(self, _w: Gtk.Widget, ev: Any) -> bool:
        if ev.detail == Gdk.NotifyType.INFERIOR:
            return False
        self._pointer_inside = False
        self._dwell.reset()
        if self.is_open and not self._holds_open():
            self._schedule_collapse()
        return False

    def _on_button_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button == 1 and not self.is_open:
            self.expand()
            return True
        return False


def run() -> None:
    """Instantiate and run the Pillqube GTK 3 main loop."""
    PillqubeApp()
    Gtk.main()
