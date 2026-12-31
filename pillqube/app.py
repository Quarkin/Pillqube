"""Main Pillqube application controller and GTK 3 floating island window."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import gc
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

try:
    import cairo
except ImportError:  # pragma: no cover - optional for click-through input masks
    cairo = None  # type: ignore[assignment]

from pillqube.core import accent as accent_mod
from pillqube.core import backup as backup_mod
from pillqube.core import config as config_mod
from pillqube.core import config_watch
from pillqube.core import layout
from pillqube.core.constants import (
    APP_NAME,
    APP_SLUG,
    APP_VERSION,
    CONFIG_DIR,
    CONFIG_FILE,
    PANELS_VERSION,
    PANEL_META,
    PanelId,
    REST_DELAY_SECONDS,
    ensure_dirs,
)
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

# Timing constants (milliseconds)
POLL_MS = 100
CONFIG_RETRY_MS = 2000
ACCENT_SETTLE_MS = 300
TICK_FALLBACK_MS = 500
COUNTDOWN_MS = 1000
DOCK_HOLD_MS = 5000
REVEAL_DELAY_MS = 100

# Layout constants (logical pixels)
BAR_CLEAR_PX = 6
BAR_CATCH_PX = 30
IDLE_TEXT_PX = 12.5
IDLE_GAP_PX = 8.0
IDLE_PAD_PX = 8.0
IDLE_MIN_SCALE = 0.82
LIVE_ART_PX = 22.0
LIVE_BARS_W_PX = 19.5
LIVE_PAD_PX = 7.0
LIVE_GAP_PX = 9.0
LIVE_LYRIC_GAP_PX = 6.0
STRIP_BADGE_H_PX = 13.0
STRIP_BADGE_INK = config_mod.Rgba(0x10, 0x10, 0x12, 0xFF)
DEFAULT_CLOCK_WIDTH_PX = 40.0
DEFAULT_POPUP_DURATION_MS = 1500


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


# --- Core state types (standalone until dedicated modules are added) ---


class Presence(str, Enum):
    NORMAL = "normal"
    SLIM = "slim"
    FULLSCREEN_CLOCK = "fullscreen_clock"
    HIDDEN = "hidden"

    def blocks_island(self) -> bool:
        return self in (Presence.HIDDEN, Presence.FULLSCREEN_CLOCK)


class ToggleDecision(str, Enum):
    EXPAND = "expand"
    COLLAPSE = "collapse"
    IGNORE = "ignore"


class ControlsAction(str, Enum):
    NOTCH = "notch"
    SYSTEM_QUICK_SETTINGS = "system_quick_settings"


class LiveMiddle(str, Enum):
    TITLE = "title"
    TITLE_AND_CLOCK = "title_and_clock"
    CLOCK = "clock"
    EMPTY = "empty"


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
    kind: str  # "volume", "mic", "caps", "brightness", "bluetooth", "bluetooth_gone", "wifi", "notification", "reminder", "note", "error"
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
        if self.kind in ("volume", "mic", "caps", "brightness"):
            return layout.SizeClass.LEVEL
        return layout.SizeClass.POPUP

    def can_wait(self) -> bool:
        return self.wait_allowed or self.kind == "reminder"

    @classmethod
    def volume(cls, level: float, muted: bool) -> PopupKind:
        label = "Muted" if muted else f"{round(max(0.0, min(1.0, level)) * 100)}%"
        icon = "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
        return cls(
            kind="volume",
            title=label,
            icon_name=icon,
            level=0.0 if muted else max(0.0, min(1.0, level)),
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
        clamped = max(0.0, min(1.0, level))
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
    """Lightweight FIFO popup queue with expiry timestamps."""

    def __init__(self) -> None:
        self._items: list[tuple[PopupKind, int]] = []  # (popup, duration_ms)
        self._deadline_ms: Optional[int] = None

    def push(self, popup: PopupKind, now_ms: int, duration_ms: int) -> None:
        dur = max(100, int(duration_ms))
        if not self._items:
            self._items.append((popup, dur))
            self._deadline_ms = now_ms + dur
            return
        # Replace an active matching level popup in-place so volume stays snappy.
        if (
            popup.size is layout.SizeClass.LEVEL
            and self._items[0][0].kind == popup.kind
        ):
            self._items[0] = (popup, dur)
            self._deadline_ms = now_ms + dur
            return
        self._items.append((popup, dur))

    def deadline(self) -> Optional[int]:
        return self._deadline_ms

    def showing(self) -> Optional[PopupKind]:
        return self._items[0][0] if self._items else None

    def current_allowed(
        self,
        now_ms: int,
        allowed: Callable[[PopupKind], bool],
    ) -> Optional[PopupKind]:
        while self._items and self._deadline_ms is not None and now_ms >= self._deadline_ms:
            self._items.pop(0)
            if self._items:
                self._deadline_ms = now_ms + self._items[0][1]
            else:
                self._deadline_ms = None

        while self._items and not allowed(self._items[0][0]):
            self._items.pop(0)
            if self._items:
                self._deadline_ms = now_ms + self._items[0][1]
            else:
                self._deadline_ms = None

        return self._items[0][0] if self._items else None

    def clear(self) -> list[PopupKind]:
        waiting = [popup for popup, _ in self._items if popup.can_wait()]
        self._items.clear()
        self._deadline_ms = None
        return waiting


class HoverDwell:
    """Requires the pointer to remain inside the hot zone for ``delay_ms``."""

    def __init__(self) -> None:
        self._entered_at_ms: Optional[int] = None
        self._blocked_until_leave: bool = False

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


@dataclass(frozen=True)
class LiveFont:
    size: float
    weight: int
    bright: bool
    align: str = "left"


@dataclass(frozen=True)
class LiveLine:
    text: str
    rect: layout.RectF
    font: LiveFont


@dataclass(frozen=True)
class LiveTextLayout:
    primary: LiveLine
    secondary: Optional[LiveLine]
    clock: Optional[tuple[layout.RectF, LiveFont]]


# --- Pure decision & geometry helpers ---


def needs_redraw(
    size: layout.SizeClass,
    changed: bool,
    before: Optional[config_mod.Rgba],
    after: Optional[config_mod.Rgba],
) -> bool:
    return changed and (size is not layout.SizeClass.SLIM or before != after)


def comes_to_front(size: layout.SizeClass, game_holds_screen: bool) -> bool:
    return (not game_holds_screen) and (
        size is layout.SizeClass.EXPANDED or size.is_popup()
    )


def live_middle(size: layout.SizeClass, show_clock: bool) -> LiveMiddle:
    if size is layout.SizeClass.MUSIC:
        return LiveMiddle.TITLE_AND_CLOCK if show_clock else LiveMiddle.TITLE
    return LiveMiddle.CLOCK if show_clock else LiveMiddle.EMPTY


def live_content_area(full: layout.RectF, has_lyric: bool) -> layout.RectF:
    gap = LIVE_LYRIC_GAP_PX if has_lyric else LIVE_GAP_PX
    x = full.x + LIVE_PAD_PX + LIVE_ART_PX + gap
    end = full.x + full.w - LIVE_PAD_PX - 4.0 - LIVE_BARS_W_PX - gap
    return layout.RectF(x=x, y=full.y, w=max(0.0, end - x), h=full.h)


def live_title_area(full: layout.RectF) -> layout.RectF:
    return live_content_area(full, False)


def live_lyric(live: LiveInfo) -> Optional[str]:
    if not live.lyric:
        return None
    cleaned = live.lyric.strip()
    return cleaned or None


def live_clock_font(has_lyric: bool) -> LiveFont:
    if has_lyric:
        return LiveFont(size=10.0, weight=600, bright=False, align="right")
    return LiveFont(size=12.5, weight=600, bright=True, align="left")


def live_text_layout(
    area: layout.RectF,
    live: LiveInfo,
    clock_w: Optional[float] = None,
) -> LiveTextLayout:
    clock_gap = 10.0
    title_share = 0.65
    mid = area.y + area.h / 2.0
    lyric = live_lyric(live)
    bounded_clock = min(clock_w, area.w / 2.0) if clock_w is not None else None
    beside_clock = (
        max(0.0, area.w - bounded_clock - clock_gap)
        if bounded_clock is not None
        else None
    )

    def _clock_at(row: layout.RectF) -> Optional[tuple[layout.RectF, LiveFont]]:
        if bounded_clock is None:
            return None
        rect = layout.RectF(
            x=row.x + row.w - bounded_clock,
            y=row.y,
            w=bounded_clock,
            h=row.h,
        )
        return (rect, live_clock_font(lyric is not None))

    if lyric is not None:
        row = layout.RectF(x=area.x, y=mid, w=area.w, h=14.0)
        title_w = beside_clock if beside_clock is not None else area.w * title_share
        title_rect = layout.RectF(x=row.x, y=row.y, w=title_w, h=row.h)
        secondary = (
            LiveLine(
                text=live.title,
                rect=title_rect,
                font=LiveFont(size=10.0, weight=400, bright=False),
            )
            if live.title
            else None
        )
        return LiveTextLayout(
            primary=LiveLine(
                text=lyric,
                rect=layout.RectF(x=area.x, y=mid - 16.0, w=area.w, h=16.0),
                font=LiveFont(size=12.5, weight=600, bright=True),
            ),
            secondary=secondary,
            clock=_clock_at(row),
        )

    song_w = beside_clock if beside_clock is not None else area.w
    song = layout.RectF(x=area.x, y=area.y, w=song_w, h=area.h)
    alone = not live.artist
    title_rect = layout.RectF(
        x=song.x,
        y=(mid - 8.0) if alone else (mid - 15.0),
        w=song.w,
        h=16.0 if alone else 15.0,
    )
    secondary = (
        LiveLine(
            text=live.artist,
            rect=layout.RectF(x=song.x, y=mid, w=song.w, h=14.0),
            font=LiveFont(size=11.0, weight=400, bright=False),
        )
        if not alone
        else None
    )
    return LiveTextLayout(
        primary=LiveLine(
            text=live.title,
            rect=title_rect,
            font=LiveFont(size=12.0, weight=600, bright=True),
        ),
        secondary=secondary,
        clock=_clock_at(area),
    )


def closed_lyric_delay(
    size: layout.SizeClass,
    paused: bool,
    presence: Presence,
    live: Optional[LiveInfo],
) -> Optional[int]:
    if (
        size is not layout.SizeClass.MUSIC
        or paused
        or presence.blocks_island()
        or live is None
        or not live.playing
    ):
        return None
    return live.next_lyric_ms


def strip_badge_rect(x: float, mid: float, text_w: float) -> layout.RectF:
    w = max(STRIP_BADGE_H_PX, text_w + 6.0)
    return layout.RectF(x=x, y=mid - STRIP_BADGE_H_PX / 2.0, w=w, h=STRIP_BADGE_H_PX)


def idle_fit_scaled(
    width: float,
    time_w: float,
    day_w: float,
    mark_w: float,
    gap: float,
    pad: float,
) -> tuple[float, bool]:
    room = width - 2.0 * pad
    if day_w <= 0.0:
        denom = max(1.0, time_w + mark_w)
        return (min(1.0, room / denom), False)
    total = time_w + gap + day_w + mark_w
    if total <= room:
        return (1.0, True)
    scale = room / max(1.0, total)
    if scale >= IDLE_MIN_SCALE:
        return (scale, True)
    denom = max(1.0, time_w + mark_w)
    return (min(1.0, room / denom), False)


def idle_fit(
    width: float,
    time_w: float,
    day_w: float,
    mark_w: float,
) -> tuple[float, bool]:
    return idle_fit_scaled(width, time_w, day_w, mark_w, IDLE_GAP_PX, IDLE_PAD_PX)


def tab_on_open(
    popup: Optional[PopupKind],
    ids: list[PanelId],
    active: int,
) -> int:
    if popup is not None and popup.kind == "notification":
        try:
            return ids.index(PanelId.NOTIFICATIONS)
        except ValueError:
            return active
    return active


def popup_allowed(popup: PopupKind, is_quiet: Callable[[], bool]) -> bool:
    return popup.kind != "notification" or not is_quiet()


def app_of_popup(popup: Optional[PopupKind]) -> Optional[tuple[str, str]]:
    if popup is not None and popup.kind == "notification" and popup.app_id:
        return (popup.app_id, popup.app)
    return None


def takes_click(popup: Optional[PopupKind]) -> bool:
    return app_of_popup(popup) is not None


def panel_ids(cfg: config_mod.Config) -> list[PanelId]:
    system_quick = (
        cfg.taskbar.enabled and cfg.taskbar.battery is config_mod.BatteryOpens.SYSTEM
    )
    order: list[PanelId] = []
    seen: set[PanelId] = set()
    for raw_name in cfg.panels:
        try:
            pid = PanelId(raw_name)
        except ValueError:
            continue
        if pid in seen or (system_quick and pid is PanelId.CONTROLS):
            continue
        seen.add(pid)
        order.append(pid)
    return order or [PanelId.MUSIC]


def tray_visible(cfg: config_mod.Config) -> bool:
    return cfg.general.show_tray_icon


def allows_island_action(paused: bool, presence: Presence) -> bool:
    return (not paused) and (not presence.blocks_island())


def polls(
    shown: bool,
    paused: bool,
    presence: Presence,
    follow: bool,
    monitor_count: int,
) -> bool:
    return shown or (
        (not paused)
        and presence is Presence.HIDDEN
        and follow
        and monitor_count > 1
    )


def held_open(until_ms: Optional[int], now_ms: int) -> bool:
    return until_ms is not None and now_ms < until_ms


def first_tab(
    active: int,
    music_idx: Optional[int],
    calendar_idx: Optional[int],
    playing: bool,
    stood_in: bool,
) -> tuple[int, bool]:
    if music_idx is not None and calendar_idx is not None:
        if active == music_idx and not playing:
            return (calendar_idx, True)
        if active == calendar_idx and playing and stood_in:
            return (music_idx, False)
    return (active, stood_in)


def controls_action(notch_can: bool) -> ControlsAction:
    return ControlsAction.NOTCH if notch_can else ControlsAction.SYSTEM_QUICK_SETTINGS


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


def slim_glow(
    music: Optional[config_mod.Rgba],
    tint_enabled: bool,
) -> Optional[config_mod.Rgba]:
    if music is None or not tint_enabled:
        return None
    return config_mod.Rgba(music.r, music.g, music.b, 0xCC)


def music_colour(
    live: Optional[config_mod.Rgba],
    tint_enabled: bool,
    size: layout.SizeClass,
) -> Optional[config_mod.Rgba]:
    if live is None or not tint_enabled or size is layout.SizeClass.EXPANDED:
        return None
    return live


def island_region(target: layout.RectI, window: layout.RectI) -> layout.RectI:
    return layout.RectI(
        left=target.left - window.left,
        top=target.top - window.top,
        right=target.right - window.left,
        bottom=target.bottom - window.top,
    )


def compute_presence(
    fullscreen: bool,
    maximized: bool,
    cfg: config_mod.IslandCfg,
) -> Presence:
    """Fallback presence computation until the dedicated presence module is added."""
    if fullscreen:
        if cfg.fullscreen_clock:
            return Presence.FULLSCREEN_CLOCK
        if cfg.hide_in_fullscreen:
            return Presence.HIDDEN
    if maximized and cfg.dodge is config_mod.Dodge.SLIM:
        return Presence.SLIM
    return Presence.NORMAL


def rest_size_for(
    presence: Presence,
    is_live: bool,
    idle: config_mod.Idle,
    music_line: bool,
    show_title_or_lyric: bool,
    pin_lyrics: bool,
) -> layout.SizeClass:
    if presence is Presence.FULLSCREEN_CLOCK:
        return layout.SizeClass.IDLE
    if pin_lyrics:
        return layout.SizeClass.MUSIC
    if presence is Presence.SLIM:
        return layout.SizeClass.SLIM
    if is_live:
        if music_line:
            return layout.SizeClass.SLIM
        return layout.SizeClass.MUSIC if show_title_or_lyric else layout.SizeClass.COLLAPSED
    if idle is config_mod.Idle.LINE:
        return layout.SizeClass.SLIM
    if idle is config_mod.Idle.CLOCK:
        return layout.SizeClass.IDLE
    return layout.SizeClass.COLLAPSED


def unseen(
    size: layout.SizeClass,
    is_live: bool,
    idle: config_mod.Idle,
) -> bool:
    return (not is_live) and idle is config_mod.Idle.HIDDEN and not size.is_popup() and size is not layout.SizeClass.EXPANDED


def toggle_action(expanded: bool, paused: bool) -> ToggleDecision:
    if paused:
        return ToggleDecision.IGNORE
    return ToggleDecision.COLLAPSE if expanded else ToggleDecision.EXPAND


def _mix_colour(
    base: config_mod.Rgba,
    accent: config_mod.Rgba,
    amount: float = 0.28,
) -> config_mod.Rgba:
    def _lerp(a: int, b: int) -> int:
        return max(0, min(255, round(a + (b - a) * amount)))

    return config_mod.Rgba(
        _lerp(base.r, accent.r),
        _lerp(base.g, accent.g),
        _lerp(base.b, accent.b),
        base.a,
    )


def clock_texts(date_mode: config_mod.ClockDate) -> tuple[str, str]:
    now = datetime.now()
    time_text = now.strftime("%H:%M")
    if date_mode is config_mod.ClockDate.NONE:
        return (time_text, "")
    if date_mode is config_mod.ClockDate.WEEKDAY:
        return (time_text, now.strftime("%a"))
    if date_mode is config_mod.ClockDate.SHORT:
        return (time_text, now.strftime("%x"))
    if date_mode is config_mod.ClockDate.ISO:
        return (time_text, now.date().isoformat())
    return (time_text, f"{now.strftime('%a')} {now.day} {now.strftime('%b')}")


def delay_to_next_minute_ms() -> int:
    now = datetime.now()
    remaining_s = 60.0 - (now.second + now.microsecond / 1_000_000.0)
    return max(250, int(remaining_s * 1000.0) + 50)


# --- Config loading & safe top-level panels saving ---


def read_config_text(path: Path) -> str:
    """Read config.toml; only a missing file counts as empty."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _unreadable_error(exc: BaseException) -> config_mod.ConfigError:
    return config_mod.ConfigError(f"can't be read: {exc}", line=None)


def load_config(
    path: Path,
) -> tuple[config_mod.Config, Optional[str], Optional[config_mod.ConfigError]]:
    """Load config.toml safely; keep retention long if the file cannot be read."""
    text: Optional[str] = None
    try:
        text = read_config_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        cfg = config_mod.Config()
        cfg.screentime.keep = config_mod.KeepTime.TWO_YEARS
        return (cfg, None, _unreadable_error(exc))

    try:
        return (config_mod.parse(text), text, None)
    except config_mod.ConfigError as exc:
        cfg = config_mod.Config()
        cfg.screentime.keep = config_mod.KeepTime.TWO_YEARS
        return (cfg, text, exc)


def load_startup_config() -> tuple[
    config_mod.Config,
    Optional[str],
    Optional[config_mod.ConfigError],
]:
    return load_config(CONFIG_FILE)


def take_config(
    holder: config_mod.ConfigHolder,
    known_text: Optional[str],
    bad_reported: bool,
    read_fn: Callable[[], str],
) -> tuple[bool, Optional[str], bool, Optional[config_mod.ConfigError]]:
    """Apply a config reload attempt while preserving the last valid settings."""
    try:
        text = read_fn()
    except UnicodeDecodeError as exc:
        if not bad_reported:
            return (False, known_text, True, _unreadable_error(exc))
        return (False, known_text, True, None)
    except OSError:
        return (False, known_text, bad_reported, None)

    was_bad = bad_reported
    if not was_bad and known_text == text:
        return (False, known_text, False, None)

    try:
        holder.reload(text)
    except config_mod.ConfigError as exc:
        return (False, text, False, exc)
    return (True, text, False, None)


def _replace_top_level_key(text: str, key: str, value_toml: str) -> str:
    """Replace or insert a top-level TOML key (handling multiline arrays)."""
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[")
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")

    out: list[str] = []
    in_header = False
    replaced = False
    skipping_brackets = 0
    insert_at: Optional[int] = None

    for raw_line in lines:
        if skipping_brackets > 0:
            skipping_brackets += raw_line.count("[") - raw_line.count("]")
            if skipping_brackets < 0:
                skipping_brackets = 0
            continue

        if not in_header and header_re.match(raw_line):
            if not replaced and insert_at is None:
                insert_at = len(out)
            in_header = True

        if not in_header and not replaced and key_re.match(raw_line):
            _, rhs = raw_line.split("=", 1)
            code_part = rhs.split("#", 1)[0]
            depth = code_part.count("[") - code_part.count("]")
            if depth > 0:
                skipping_brackets = depth
            ending = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else newline)
            out.append(f"{key} = {value_toml}{ending}")
            replaced = True
            continue

        out.append(raw_line)

    if not replaced:
        entry = f"{key} = {value_toml}{newline}"
        if insert_at is not None:
            out.insert(insert_at, entry)
        else:
            if out and not out[-1].endswith(("\n", "\r\n")):
                out[-1] += newline
            out.append(entry)

    return ("\ufeff" if has_bom else "") + "".join(out)


def _save_panel_order(panels: list[str], current_text: str) -> Optional[str]:
    """Persist updated top-level ``panels`` and ``panels_version`` to config.toml."""
    panels_toml = "[" + ", ".join(json.dumps(p) for p in panels) + "]"
    updated = _replace_top_level_key(current_text, "panels", panels_toml)
    updated = _replace_top_level_key(updated, "panels_version", str(PANELS_VERSION))
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing to write invalid panel order update: %s", exc)
        return None
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(updated, encoding="utf-8")
        return updated
    except OSError as exc:
        logger.debug("could not write panel order: %s", exc)
        return None


def _reorder_full_panel_list(existing: list[str], shown: list[PanelId]) -> list[str]:
    shown_values = [pid.value for pid in shown]
    shown_set = set(shown_values)
    hidden_tail = [item for item in existing if item not in shown_set]
    return [*shown_values, *hidden_tail]


# --- Panel registry (modules plug in here as they are added) ---


PanelFactory = Callable[[Any], BasePanel]
_PANEL_FACTORIES: dict[PanelId, PanelFactory] = {}


def register_panel_factory(panel_id: PanelId, factory: PanelFactory) -> None:
    """Register a concrete panel builder for ``panel_id``."""
    _PANEL_FACTORIES[panel_id] = factory


class PlaceholderPanel(BasePanel):
    """Lightweight placeholder tab until the module for ``panel_id`` is added."""

    def __init__(self, app_ctx: Any, panel_id: PanelId) -> None:
        self.panel_id = panel_id
        super().__init__(app_ctx)

    def build(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        title = Gtk.Label(label=self.title)
        title.get_style_context().add_class("pq-title")
        subtitle = Gtk.Label(label="Ready for its module.")
        subtitle.get_style_context().add_class("pq-subtext")
        box.pack_start(title, False, False, 0)
        box.pack_start(subtitle, False, False, 0)
        return box


def make_panel(panel_id: PanelId, app_ctx: Any) -> BasePanel:
    factory = _PANEL_FACTORIES.get(panel_id)
    if factory is not None:
        return factory(app_ctx)
    return PlaceholderPanel(app_ctx, panel_id)


def arrange_panels(
    ids: list[PanelId],
    existing: list[BasePanel],
    app_ctx: Any,
) -> list[BasePanel]:
    """Reorder panels, reusing active instances and shutting down removed ones."""
    by_id: dict[PanelId, BasePanel] = {panel.panel_id: panel for panel in existing}
    arranged: list[BasePanel] = []
    kept_ids: set[PanelId] = set()
    for pid in ids:
        kept_ids.add(pid)
        panel = by_id.get(pid)
        if panel is None:
            panel = make_panel(pid, app_ctx)
        arranged.append(panel)
    for pid, panel in by_id.items():
        if pid not in kept_ids:
            panel.shutdown()
    return arranged


# --- Monitor helpers (GDK logical coordinates match GTK move/resize) ---


def _enumerate_monitors() -> list[MonitorInfo]:
    display = Gdk.Display.get_default()
    if display is None:
        return []
    primary = display.get_primary_monitor()
    monitors: list[MonitorInfo] = []
    count = display.get_n_monitors()
    for idx in range(count):
        mon = display.get_monitor(idx)
        geo = mon.get_geometry()
        wa = mon.get_workarea()
        model = mon.get_model() or f"monitor-{idx}"
        mon_id = f"{idx}:{model}"
        monitors.append(
            MonitorInfo(
                id=mon_id,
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
    if seat is None:
        return None
    pointer = seat.get_pointer()
    if pointer is None:
        return None
    _screen, x, y = pointer.get_position()
    return (int(x), int(y))


def _monitor_at(monitors: list[MonitorInfo], x: int, y: int) -> Optional[MonitorInfo]:
    for mon in monitors:
        if mon.rect.contains(x, y):
            return mon
    return None


def _pick_monitor(
    cfg: config_mod.Config,
    monitors: list[MonitorInfo],
    cursor_xy: Optional[tuple[int, int]],
) -> Optional[MonitorInfo]:
    if not monitors:
        return None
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
        found = _monitor_at(monitors, cursor_xy[0], cursor_xy[1])
        if found is not None:
            return found
    for mon in monitors:
        if mon.primary:
            return mon
    return monitors[0]


# --- Main Pillqube GTK 3 Application ---


class PillqubeApp:
    """Owns configuration, floating island window, popups, panels, and timers."""

    def __init__(self) -> None:
        ensure_dirs()
        backup_mod.finish()

        cfg, cfg_text, startup_err = load_startup_config()
        self.cfg = config_mod.ConfigHolder(cfg)
        self._config_text: Optional[str] = cfg_text
        self._config_bad: bool = False
        self._started_at: float = time.monotonic()

        self._monitors: list[MonitorInfo] = _enumerate_monitors()
        self._monitor: MonitorInfo = _pick_monitor(
            self.cfg.current, self._monitors, _pointer_position()
        ) or MonitorInfo(
            id="default",
            rect=layout.RectI(0, 0, 1920, 1080),
            workarea=layout.RectI(0, 0, 1920, 1080),
            scale=1.0,
            primary=True,
        )

        self._size: layout.SizeClass = layout.SizeClass.IDLE
        self._presence: Presence = Presence.NORMAL
        self._dwell = HoverDwell()
        self._paused = False
        self._menu_open = False
        self._stood_in = False
        self._held_until_ms: Optional[int] = None
        self._target_rect = layout.RectI()
        self._area = self._island_area()
        self._tinted: Optional[config_mod.Rgba] = None
        self._solid_now = False
        self._click_through = False
        self._shutting_down = False
        self._restarting = False

        self._popups = PopupQueue()
        self._waiting: list[PopupKind] = []
        self._panels: list[BasePanel] = arrange_panels(
            panel_ids(self.cfg.current), [], self
        )
        self._active = 0
        self._tab_buttons: list[Gtk.Button] = []
        self._drag_tab_id: Optional[PanelId] = None

        # GLib timer handles
        self._poll_timer: Optional[int] = None
        self._collapse_timer: Optional[int] = None
        self._popup_timer: Optional[int] = None
        self._tick_timer: Optional[int] = None
        self._idle_timer: Optional[int] = None
        self._lyric_timer: Optional[int] = None
        self._rest_timer: Optional[int] = None
        self._reveal_timer: Optional[int] = None
        self._config_timer: Optional[int] = None
        self._accent_timer: Optional[int] = None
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
        self._place(self._rest_size())
        self._render_state()
        self._apply_visibility()
        self._schedule_rest()

        if self._config_text is None:
            self._schedule_config_retry()
        if startup_err is not None:
            self.push_popup(PopupKind.error(str(startup_err)))

    # --- Properties exposed to panels ---

    @property
    def config(self) -> config_mod.Config:
        return self.cfg.current

    @property
    def size(self) -> layout.SizeClass:
        return self._size

    @property
    def presence(self) -> Presence:
        return self._presence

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
        win.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        win.set_resizable(False)
        win.set_accept_focus(False)
        win.set_app_paintable(True)
        win.get_style_context().add_class("pillqube-root")

        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            win.set_visual(visual)

        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # Root container receiving dynamic background/radius styling
        self._shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._shell.set_name("pillqube-shell")
        self._shell.set_hexpand(True)
        self._shell.set_vexpand(True)

        # View switcher: slim, idle, music/collapsed, popup, expanded
        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._mode_stack.set_transition_duration(120)
        self._shell.pack_start(self._mode_stack, True, True, 0)

        # 1. Slim line view
        self._slim_box = Gtk.Box()
        self._slim_box.set_name("pillqube-slim")
        self._mode_stack.add_named(self._slim_box, "slim")

        # 2. Idle clock view
        self._idle_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._idle_box.set_halign(Gtk.Align.CENTER)
        self._idle_box.set_valign(Gtk.Align.CENTER)
        self._idle_time = Gtk.Label()
        self._idle_time.set_name("pq-idle-time")
        self._idle_day = Gtk.Label()
        self._idle_day.set_name("pq-idle-day")
        self._idle_badge = Gtk.Label()
        self._idle_badge.set_name("pq-badge")
        self._idle_box.pack_start(self._idle_time, False, False, 0)
        self._idle_box.pack_start(self._idle_day, False, False, 0)
        self._idle_box.pack_start(self._idle_badge, False, False, 0)
        self._mode_stack.add_named(self._idle_box, "idle")

        # 3. Closed live/music strip view
        self._live_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._live_box.set_valign(Gtk.Align.CENTER)
        self._live_box.set_margin_start(10)
        self._live_box.set_margin_end(10)
        self._live_icon = Gtk.Image.new_from_icon_name(
            "audio-x-generic-symbolic", Gtk.IconSize.MENU
        )
        self._live_text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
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
        self._live_badge = Gtk.Label()
        self._live_badge.set_name("pq-badge")
        self._live_box.pack_start(self._live_icon, False, False, 0)
        self._live_box.pack_start(self._live_text_col, True, True, 0)
        self._live_box.pack_start(self._live_clock, False, False, 0)
        self._live_box.pack_start(self._live_badge, False, False, 0)
        self._mode_stack.add_named(self._live_box, "live")

        # 4. Popup view (level or two-line notification)
        self._popup_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._popup_box.set_valign(Gtk.Align.CENTER)
        self._popup_box.set_margin_start(14)
        self._popup_box.set_margin_end(14)
        self._popup_icon = Gtk.Image()
        self._popup_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._popup_title = Gtk.Label()
        self._popup_title.set_name("pq-popup-title")
        self._popup_title.set_xalign(0.0)
        self._popup_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._popup_body = Gtk.Label()
        self._popup_body.set_name("pq-popup-body")
        self._popup_body.set_xalign(0.0)
        self._popup_body.set_ellipsize(Pango.EllipsizeMode.END)
        self._popup_bar = Gtk.ProgressBar()
        self._popup_bar.set_name("pq-popup-bar")
        self._popup_col.pack_start(self._popup_title, False, False, 0)
        self._popup_col.pack_start(self._popup_body, False, False, 0)
        self._popup_col.pack_start(self._popup_bar, False, False, 0)
        self._popup_box.pack_start(self._popup_icon, False, False, 0)
        self._popup_box.pack_start(self._popup_col, True, True, 0)
        self._mode_stack.add_named(self._popup_box, "popup")

        # 5. Expanded tabbed shell
        self._expanded_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._expanded_box.set_margin_start(14)
        self._expanded_box.set_margin_end(14)
        self._expanded_box.set_margin_top(10)
        self._expanded_box.set_margin_bottom(12)

        self._tab_scroller = Gtk.ScrolledWindow()
        self._tab_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._tab_scroller.set_overlay_scrolling(True)
        self._tab_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._tab_bar.set_name("pq-tab-bar")
        self._tab_scroller.add(self._tab_bar)
        self._tab_scroller.add_events(Gdk.EventMask.SCROLL_MASK)
        self._tab_scroller.connect("scroll-event", self._on_tab_bar_scroll)

        self._panel_stack = Gtk.Stack()
        self._panel_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._panel_stack.set_transition_duration(120)

        self._expanded_box.pack_start(self._tab_scroller, False, False, 0)
        self._expanded_box.pack_start(self._panel_stack, True, True, 0)
        self._mode_stack.add_named(self._expanded_box, "expanded")

        event_box = Gtk.EventBox()
        event_box.set_visible_window(False)
        event_box.add(self._shell)
        event_box.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.
