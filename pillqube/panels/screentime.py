"""Screen time panel: local X11 active-window tracker, charts, and app breakdown."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import cairo

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import (
    DATA_DIR,
    PanelId,
    SCREENTIME_ACTIVE_DAYS,
    SCREENTIME_POLL_SECONDS,
)
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

RECENT_FILENAME = "screentime.json"
OLDER_FILENAME = "screentime-older.json"
LEFT_WIDTH_PX = 210
MAX_APPS_SHOWN = 30
MINUTE_MS = 60_000
CLEAR_CONFIRM_MS = 4000
TICK_MS = 5000
FAST_TICK_MS = 500
FLUSH_INTERVAL_MS = 60_000
IDLE_CUTOFF_MS = 300_000  # 5 minutes without input pauses counting (requires xprintidle)
DANGER = Rgba(0xFF, 0x6B, 0x62, 0xFF)
ON_ACCENT_DARK = Rgba(0x10, 0x10, 0x12, 0xFF)
ON_ACCENT_LIGHT = Rgba(0xFF, 0xFF, 0xFF, 0xFF)

_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


def _day_num(d: date) -> int:
    return d.toordinal() - _EPOCH_ORDINAL


def _day_from_num(num: int) -> date:
    return date.fromordinal(_EPOCH_ORDINAL + num)


def _today_num() -> int:
    return _day_num(date.today())


def _tick_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clear_confirmed(armed_ms: Optional[int], now_ms: int) -> bool:
    return armed_ms is not None and 0 <= (now_ms - armed_ms) < CLEAR_CONFIRM_MS


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _on_accent(colour: Rgba) -> Rgba:
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return ON_ACCENT_DARK if lum > 140.0 else ON_ACCENT_LIGHT


def time_text(ms: int) -> str:
    """Format duration compactly (e.g., ``45s``, ``12m``, ``2h 15m``)."""
    total_s = max(0, int(ms) // 1000)
    if total_s < 60:
        return f"{total_s}s"
    total_m = total_s // 60
    hours, minutes = divmod(total_m, 60)
    if hours == 0:
        return f"{minutes}m"
    if minutes == 0:
        return f"{hours}h"
    return f"{hours}h {minutes}m"


def short_time_text(ms: int) -> str:
    """Format hero total duration cleanly for the top-left summary."""
    total_m = max(0, int(ms) // 60_000)
    hours, minutes = divmod(total_m, 60)
    if hours == 0:
        return f"{minutes}m" if total_m > 0 else "0m"
    if minutes == 0:
        return f"{hours}h"
    return f"{hours}h {minutes}m"


def change_text(percent: int) -> str:
    if percent == 0:
        return "Same as before"
    if percent < 0:
        return f"{-percent}% less"
    return f"{percent}% more"


def heat_strength(ms: int, peak_ms: int) -> int:
    part = max(0.0, min(1.0, float(ms) / float(max(1, peak_ms))))
    return int(0x30 + (part ** 1.5) * (0xFF - 0x30))


def heat_ink(accent: Rgba, strength: int, theme_text: Rgba) -> Rgba:
    dark_words = _on_accent(theme_text).r == 0xFF
    glass = 225.0 if dark_words else 40.0
    a = float(strength) / 255.0
    mix = lambda c: int(float(c) * a + glass * (1.0 - a))
    return _on_accent(Rgba(mix(accent.r), mix(accent.g), mix(accent.b), 0xFF))


def _month_range(year: int, month: int) -> tuple[int, int]:
    first = date(year, month, 1)
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return (_day_num(first), _day_num(last))


def _move_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    y, m_zero = divmod(total, 12)
    return (y, m_zero + 1)


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _detect_week_start() -> int:
    try:
        proc = subprocess.run(
            ["locale", "first_weekday"],
            capture_output=True,
            text=True,
            timeout=1.0,
            env=_cmd_env(),
            check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and _ASCII_DIGITS_RE.fullmatch(raw):
            val = int(raw)
            if 1 <= val <= 7:
                return (val - 2) % 7
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        pass
    return 0


# --- Span model ---


class Scale(str, Enum):
    WEEK = "week"
    MONTH = "month"
    YEAR = "year"


@dataclass(frozen=True)
class Span:
    scale: Scale
    anchor_day: int  # end day for week, or representative day inside month/year
    day: Optional[int] = None  # selected single day when drilled into

    @classmethod
    def today(cls, today_num: int) -> Span:
        return cls(scale=Scale.WEEK, anchor_day=today_num, day=today_num)

    @classmethod
    def of_month(cls, year: int, month: int) -> Span:
        return cls(scale=Scale.MONTH, anchor_day=_day_num(date(year, month, 1)), day=None)

    def is_today(self, today_num: int) -> bool:
        return self.scale is Scale.WEEK and self.day == today_num

    def month_tuple(self) -> tuple[int, int]:
        d = _day_from_num(self.anchor_day)
        return (d.year, d.month)

    def chart_range(self) -> tuple[int, int]:
        if self.scale is Scale.WEEK:
            return (self.anchor_day - 6, self.anchor_day)
        if self.scale is Scale.MONTH:
            y, m = self.month_tuple()
            return _month_range(y, m)
        y, _ = self.month_tuple()
        return (_day_num(date(y, 1, 1)), _day_num(date(y, 12, 31)))

    def days_range(self) -> tuple[int, int]:
        if self.day is not None:
            return (self.day, self.day)
        return self.chart_range()

    def needs_older(self, today_num: int) -> bool:
        start, _ = self.chart_range()
        return start <= (today_num - SCREENTIME_ACTIVE_DAYS)

    def scaled(self, new_scale: Scale, today_num: int) -> Span:
        if new_scale is Scale.WEEK:
            return Span(scale=Scale.WEEK, anchor_day=today_num, day=None)
        if new_scale is Scale.MONTH:
            return Span(scale=Scale.MONTH, anchor_day=today_num, day=None)
        return Span(scale=Scale.YEAR, anchor_day=today_num, day=None)

    def picked(self, day_num: int) -> Span:
        return Span(scale=self.scale, anchor_day=self.anchor_day, day=day_num)

    def can_move(self, delta: int, first_day: Optional[int], today_num: int) -> bool:
        if delta > 0:
            if self.scale is Scale.WEEK:
                if self.day is not None:
                    return self.day < today_num
                return self.anchor_day < today_num
            if self.scale is Scale.MONTH:
                y, m = self.month_tuple()
                td = _day_from_num(today_num)
                return (y, m) < (td.year, td.month)
            y, _ = self.month_tuple()
            return y < _day_from_num(today_num).year
        if first_day is None:
            return False
        if self.scale is Scale.WEEK and self.day is not None:
            return self.day > first_day
        start, _ = self.chart_range()
        return start > first_day

    def moved(self, delta: int, today_num: int) -> Span:
        td = _day_from_num(today_num)
        if self.scale is Scale.WEEK:
            if self.day is not None:
                nxt = min(today_num, self.day + delta)
                new_anchor = self.anchor_day
                if nxt > new_anchor:
                    new_anchor = nxt
                elif nxt < new_anchor - 6:
                    new_anchor = min(today_num, nxt + 6)
                return Span(scale=Scale.WEEK, anchor_day=new_anchor, day=nxt)
            end = min(today_num, self.anchor_day + 7 * delta)
            return Span(scale=Scale.WEEK, anchor_day=end, day=None)
        if self.scale is Scale.MONTH:
            y, m = _move_month(*self.month_tuple(), delta)
            if (y, m) > (td.year, td.month):
                y, m = td.year, td.month
            return Span.of_month(y, m)
        y, _ = self.month_tuple()
        ny = max(1970, min(td.year, y + delta))
        return Span(scale=Scale.YEAR, anchor_day=_day_num(date(ny, 1, 1)), day=None)

    def passed(self, old_today: int, new_today: int) -> Span:
        if new_today != old_today and self.is_today(old_today):
            return Span.today(new_today)
        return self

    def compared_ranges(
        self, today_num: int
    ) -> Optional[tuple[tuple[int, int], tuple[int, int]]]:
        if self.day is not None:
            return None
        start, end = self.chart_range()
        clamped_end = min(end, today_num)
        if clamped_end < start:
            return None
        span_days = clamped_end - start + 1
        prev_end = start - 1
        prev_start = prev_end - span_days + 1
        return ((start, clamped_end), (prev_start, prev_end))

    def label(self, today_num: int) -> str:
        cur_year = _day_from_num(today_num).year
        if self.day is not None:
            diff = self.day - today_num
            if diff == 0:
                return "Today"
            if diff == -1:
                return "Yesterday"
            d = _day_from_num(self.day)
            if d.year != cur_year:
                return f"{d.day} {d.strftime('%b')} {d.year}"
            return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"
        if self.scale is Scale.WEEK:
            start, end = self.chart_range()
            if end == today_num:
                return "Last 7 days"
            sd, ed = _day_from_num(start), _day_from_num(end)
            if sd.year != ed.year:
                return f"{sd.day} {sd.strftime('%b')} {sd.year} – {ed.day} {ed.strftime('%b')} {ed.year}"
            if ed.year != cur_year:
                return f"{sd.day} {sd.strftime('%b')} – {ed.day} {ed.strftime('%b')} {ed.year}"
            return f"{sd.day} {sd.strftime('%b')} – {ed.day} {ed.strftime('%b')}"
        if self.scale is Scale.MONTH:
            y, m = self.month_tuple()
            return f"{date(y, m, 1).strftime('%B')} {y}"
        y, _ = self.month_tuple()
        return str(y)


# --- Log & history storage ---


@dataclass(frozen=True)
class UsedApp:
    name: str
    front: int
    behind: int


@dataclass
class DayLog:
    front: dict[str, int] = field(default_factory=dict)  # app -> ms
    behind: dict[str, int] = field(default_factory=dict)  # app -> ms

    def to_dict(self) -> dict[str, Any]:
        return {"front": dict(self.front), "behind": dict(self.behind)}

    @classmethod
    def from_dict(cls, raw: Any) -> DayLog:
        if not isinstance(raw, dict):
            return cls()
        front_raw = raw.get("front")
        behind_raw = raw.get("behind")
        front: dict[str, int] = {}
        behind: dict[str, int] = {}
        if isinstance(front_raw, dict):
            for k, v in front_raw.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    front[k] = v
        if isinstance(behind_raw, dict):
            for k, v in behind_raw.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    behind[k] = v
        return cls(front=front, behind=behind)


class TimeLog:
    """Maps integer day numbers to ``DayLog`` records."""

    def __init__(self, days: Optional[dict[int, DayLog]] = None) -> None:
        self.days: dict[int, DayLog] = dict(days) if days is not None else {}

    def add_front(self, day_num: int, app_name: str, ms: int) -> None:
        if not app_name or ms <= 0:
            return
        entry = self.days.setdefault(day_num, DayLog())
        entry.front[app_name] = entry.front.get(app_name, 0) + int(ms)

    def first_day(self) -> Optional[int]:
        return min(self.days.keys()) if self.days else None

    def total_in(self, start: int, end: int) -> int:
        total = 0
        for d_num, d_log in self.days.items():
            if start <= d_num <= end:
                total += sum(d_log.front.values())
        return total

    def used_days_in(self, start: int, end: int) -> int:
        return sum(
            1
            for d_num, d_log in self.days.items()
            if start <= d_num <= end and sum(d_log.front.values()) > 0
        )

    def prune_before(self, cutoff_day: int) -> list[tuple[int, DayLog]]:
        removed: list[tuple[int, DayLog]] = []
        for d_num in list(self.days.keys()):
            if d_num < cutoff_day:
                removed.append((d_num, self.days.pop(d_num)))
        return removed

    def merge(self, other: dict[int, DayLog]) -> None:
        for d_num, d_log in other.items():
            target = self.days.setdefault(d_num, DayLog())
            for k, v in d_log.front.items():
                target.front[k] = target.front.get(k, 0) + v
            for k, v in d_log.behind.items():
                target.behind[k] = target.behind.get(k, 0) + v

    def to_dict(self) -> dict[str, Any]:
        return {str(d): log.to_dict() for d, log in sorted(self.days.items())}

    @classmethod
    def from_dict(cls, raw: Any) -> TimeLog:
        days: dict[int, DayLog] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and _ASCII_DIGITS_RE.fullmatch(k):
                    days[int(k)] = DayLog.from_dict(v)
        return cls(days)


def _merge_apps(
    recent: TimeLog, older: Optional[TimeLog], start: int, end: int
) -> list[UsedApp]:
    front_map: dict[str, int] = {}
    behind_map: dict[str, int] = {}
    for source in (older, recent):
        if source is None:
            continue
        for d_num, d_log in source.days.items():
            if not (start <= d_num <= end):
                continue
            for app, ms in d_log.front.items():
                front_map[app] = front_map.get(app, 0) + ms
            for app, ms in d_log.behind.items():
                behind_map[app] = behind_map.get(app, 0) + ms
    items = [
        UsedApp(name=app, front=ms, behind=behind_map.get(app, 0))
        for app, ms in front_map.items()
        if ms > 0
    ]
    items.sort(key=lambda a: (-a.front, a.name.lower()))
    return items


# --- X11 active-window & idle probes (run off the GTK main thread) ---


def _is_user_idle(xprintidle_bin: Optional[str]) -> bool:
    """Return True when ``xprintidle`` reports inactivity at or above ``IDLE_CUTOFF_MS``."""
    if not xprintidle_bin:
        return False
    try:
        proc = subprocess.run(
            [xprintidle_bin],
            capture_output=True,
            text=True,
            timeout=0.4,
            env=_cmd_env(),
            check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and _ASCII_DIGITS_RE.fullmatch(raw):
            return int(raw) >= IDLE_CUTOFF_MS
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        pass
    return False


def _active_x11_app_name(
    xdotool_bin: Optional[str] = None,
    last_wid: Optional[str] = None,
    last_app: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(wid, app_name)`` via cached ``xdotool`` (skips Pillqube itself).

    Fast-paths unchanged window IDs to avoid spawning ``getwindowpid`` and
    ``getwindowclassname`` subprocesses on every poll.
    """
    exe = xdotool_bin if xdotool_bin is not None else shutil.which("xdotool")
    if not exe:
        return (None, None)
    env = _cmd_env()
    try:
        wid_proc = subprocess.run(
            [exe, "getactivewindow"],
            capture_output=True,
            text=True,
            timeout=0.6,
            env=env,
            check=False,
        )
        if wid_proc.returncode != 0:
            return (None, None)
        wid = wid_proc.stdout.strip()
        if not _ASCII_DIGITS_RE.fullmatch(wid):
            return (None, None)

        if last_wid is not None and wid == last_wid:
            return (wid, last_app)

        pid_proc = subprocess.run(
            [exe, "getwindowpid", wid],
            capture_output=True,
            text=True,
            timeout=0.6,
            env=env,
            check=False,
        )
        if pid_proc.returncode == 0 and pid_proc.stdout.strip() == str(os.getpid()):
            return (wid, None)

        cls_proc = subprocess.run(
            [exe, "getwindowclassname", wid],
            capture_output=True,
            text=True,
            timeout=0.6,
            env=env,
            check=False,
        )
        if cls_proc.returncode != 0:
            return (None, None)
        raw = cls_proc.stdout.strip()
        if not raw:
            return (wid, None)
        app_name = raw[0].upper() + raw[1:] if raw.islower() else raw
        return (wid, app_name)
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return (None, None)


def _probe_active_window(
    xdotool_bin: Optional[str],
    xprintidle_bin: Optional[str],
    last_wid: Optional[str],
    last_app: Optional[str],
) -> tuple[Optional[str], Optional[str], bool]:
    """Return ``(wid, app_name, is_idle)`` on a background worker thread."""
    if _is_user_idle(xprintidle_bin):
        return (None, None, True)
    wid, app_name = _active_x11_app_name(xdotool_bin, last_wid, last_app)
    return (wid, app_name, False)


def _build_icon_map() -> dict[str, Gio.Icon]:
    icons: dict[str, Gio.Icon] = {}
    try:
        for info in Gio.AppInfo.get_all():
            gicon = info.get_icon()
            if gicon is None:
                continue
            keys: list[str] = []
            name = (info.get_name() or "").strip().lower()
            if name:
                keys.append(name)
            exe = info.get_executable()
            if exe:
                base = Path(exe).name.lower()
                if base:
                    keys.append(base)
            app_id = (info.get_id() or "").lower()
            if app_id.endswith(".desktop"):
                stem = app_id[:-8]
                keys.append(stem)
                if "." in stem:
                    keys.append(stem.rsplit(".", 1)[-1])
            if isinstance(info, Gio.DesktopAppInfo):
                startup_cls = (info.get_string("StartupWMClass") or "").strip().lower()
                if startup_cls:
                    keys.append(startup_cls)
            for key in keys:
                if key and key not in icons:
                    icons[key] = gicon
    except Exception:  # noqa: BLE001
        pass
    return icons


# --- Screen Time Panel ---


class TimePanel(BasePanel):
    """GTK 3 Screen Time tab with local tracking, two-tier logs, and heat/bar charts."""

    panel_id = PanelId.SCREENTIME

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._recent_path = DATA_DIR / RECENT_FILENAME
        self._older_path = DATA_DIR / OLDER_FILENAME

        self._xdotool_bin: Optional[str] = shutil.which("xdotool")
        self._xprintidle_bin: Optional[str] = shutil.which("xprintidle")
        self._last_wid: Optional[str] = None
        self._last_app: Optional[str] = None
        self._probe_inflight: bool = False
        self._last_poll_wall_s: Optional[float] = None

        self._store_locked: bool = False
        self._recent: TimeLog = self._load_initial_recent()
        self._older: Optional[TimeLog] = None
        self._older_loaded = False
        self._older_loading = False
        self._older_seq = 0
        self._keep_days = self._configured_keep_days()
        self._enabled = self._configured_enabled()

        today = _today_num()
        self._today = today
        self._span = Span.today(today)
        self._week_start = 0
        self._week_start_loaded = False
        self._clear_armed_ms: Optional[int] = None
        self._clear_armed_shown: Optional[bool] = None
        self._clear_gen: int = 0

        self._dirty = False
        self._edit_gen = 0
        self._flush_pending = False
        self._last_flush_ms = _tick_ms()
        self._sealed_warned = False
        self._saver = kept.Saver()
        self._stopped = False

        self._icon_map: Optional[dict[str, Gio.Icon]] = None
        self._poll_timer: Optional[int] = None
        self._tick_timer: Optional[int] = None
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._apps_sig: Optional[tuple[Any, ...]] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached = False

        self._sync_polling()

    def _configured_keep_days(self) -> int:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return 14
        return cfg.screentime.keep.days()

    def _configured_enabled(self) -> bool:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return True
        return bool(getattr(cfg.screentime, "enabled", True))

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    # --- Storage loading / unlocking ---

    def _load_initial_recent(self) -> TimeLog:
        try:
            raw = kept.try_load(self._recent_path, dict, expected_type=dict)
        except kept.SealedFileError as exc:
            logger.warning("screentime.json is sealed and locked: %s", exc)
            self._store_locked = True
            return TimeLog()
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", self._recent_path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(self._recent_path)
                except OSError:
                    pass
            self._store_locked = False
            return TimeLog()

        self._store_locked = False
        return TimeLog.from_dict(raw)

    def _try_unlock_recent(self) -> bool:
        if not self._store_locked:
            return True
        try:
            raw = kept.try_load(self._recent_path, dict, expected_type=dict)
        except kept.SealedFileError:
            return False
        except (OSError, ValueError) as exc:
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(self._recent_path)
                except OSError:
                    pass
            self._store_locked = False
            return True

        session_days = self._recent.days
        loaded = TimeLog.from_dict(raw)
        if session_days:
            loaded.merge(session_days)
            self._dirty = True
            self._edit_gen += 1
        self._recent = loaded
        self._store_locked = False
        self._sealed_warned = False
        if self._dirty:
            self._flush_logs(block=False)
        return True

    # --- Background tracking & persistence ---

    def _sync_polling(self) -> None:
        should_run = (not self._stopped) and self._enabled and bool(self._xdotool_bin)
        if should_run and self._poll_timer is None:
            self._last_poll_wall_s = time.time()
            self._poll_timer = GLib.timeout_add_seconds(
                SCREENTIME_POLL_SECONDS, self._on_poll
            )
        elif not should_run and self._poll_timer is not None:
            GLib.source_remove(self._poll_timer)
            self._poll_timer = None
            self._last_wid = None
            self._last_app = None

    def _on_poll(self) -> bool:
        if self._stopped or not self._enabled or not self._xdotool_bin:
            self._poll_timer = None
            return False
        if self._probe_inflight:
            return True

        now_wall = time.time()
        suspend_gap = (
            self._last_poll_wall_s is not None
            and (now_wall - self._last_poll_wall_s) > (SCREENTIME_POLL_SECONDS * 3)
        )
        self._last_poll_wall_s = now_wall

        self._probe_inflight = True
        clear_gen = self._clear_gen
        xdotool_bin = self._xdotool_bin
        xprintidle_bin = self._xprintidle_bin
        last_wid = self._last_wid
        last_app = self._last_app

        def _work() -> tuple[Optional[str], Optional[str], bool]:
            return _probe_active_window(xdotool_bin, xprintidle_bin, last_wid, last_app)

        def _done(result: Any, err: Optional[Exception]) -> None:
            self._probe_inflight = False
            if self._stopped or clear_gen != self._clear_gen:
                return
            if err is not None or not isinstance(result, tuple):
                return
            wid, app_name, is_idle = result
            self._last_wid = wid
            self._last_app = app_name
            if not is_idle and not suspend_gap and app_name:
                today = _today_num()
                self._recent.add_front(today, app_name, SCREENTIME_POLL_SECONDS * 1000)
                self._dirty = True
                self._edit_gen += 1
                if (_tick_ms() - self._last_flush_ms) >= FLUSH_INTERVAL_MS:
                    self._flush_logs(block=False)

        try:
            run_background(_work, _done)
        except Exception:  # noqa: BLE001
            self._probe_inflight = False
        return True

    def _build_save_snapshot(
        self, today: int
    ) -> tuple[dict[str, Any], dict[str, Any], list[int], int]:
        active_cutoff = today - SCREENTIME_ACTIVE_DAYS + 1
        keep_cutoff = today - self._keep_days + 1
        active_dict: dict[str, Any] = {}
        overflow_dict: dict[str, Any] = {}
        overflow_days: list[int] = []
        for d_num, d_log in sorted(self._recent.days.items()):
            if d_num >= active_cutoff:
                active_dict[str(d_num)] = d_log.to_dict()
            else:
                overflow_dict[str(d_num)] = d_log.to_dict()
                overflow_days.append(d_num)
        return (active_dict, overflow_dict, overflow_days, keep_cutoff)

    @staticmethod
    def _write_logs_to_disk(
        recent_path: Path,
        older_path: Path,
        active_dict: dict[str, Any],
        overflow_dict: dict[str, Any],
        keep_cutoff: int,
        want_older: bool,
    ) -> tuple[Optional[TimeLog], Optional[str]]:
        updated_older: Optional[TimeLog] = None
        if overflow_dict:
            try:
                raw_older = kept.try_load(older_path, dict, expected_type=dict)
            except kept.SealedFileError:
                return (None, "sealed")
            except (OSError, ValueError) as exc:
                if kept.is_damaged(exc):
                    try:
                        kept.put_aside(older_path)
                    except OSError:
                        pass
                raw_older = {}

            older = TimeLog.from_dict(raw_older)
            overflow_logs = {
                int(k): DayLog.from_dict(v)
                for k, v in overflow_dict.items()
                if _ASCII_DIGITS_RE.fullmatch(k)
            }
            older.merge(overflow_logs)
            older.prune_before(keep_cutoff)
            use_seal_older = kept.has_sealer() or kept.is_sealed_file(older_path)
            try:
                kept.save(older_path, older.to_dict(), seal=use_seal_older)
            except kept.SealedFileError:
                return (None, "sealed")
            except Exception as exc:  # noqa: BLE001
                logger.debug("screentime-older save failed: %s", exc)
                return (None, "io")
            if want_older:
                updated_older = older

        use_seal_recent = kept.has_sealer() or kept.is_sealed_file(recent_path)
        try:
            kept.save(recent_path, active_dict, seal=use_seal_recent)
        except kept.SealedFileError:
            return (None, "sealed")
        except Exception as exc:  # noqa: BLE001
            logger.debug("screentime save failed: %s", exc)
            return (None, "io")
        return (updated_older, None)

    def _flush_logs(self, *, block: bool = False) -> None:
        if self._store_locked or not self._dirty:
            return
        if not block and self._saver.busy():
            self._flush_pending = True
            return

        today = _today_num()
        active_dict, overflow_dict, overflow_days, keep_cutoff = self._build_save_snapshot(today)
        recent_path = self._recent_path
        older_path = self._older_path
        want_older = self._older_loaded
        recent_gen = self._edit_gen
        clear_gen = self._clear_gen

        if block:
            self._saver.wait()
            updated_older, err_kind = self._write_logs_to_disk(
                recent_path, older_path, active_dict, overflow_dict, keep_cutoff, want_older
            )
            self._apply_flush_result(
                clear_gen, recent_gen, overflow_days, updated_older, err_kind, allow_retry=False
            )
            return

        self._flush_pending = False
        self._last_flush_ms = _tick_ms()

        def _job() -> None:
            updated_older, err_kind = self._write_logs_to_disk(
                recent_path, older_path, active_dict, overflow_dict, keep_cutoff, want_older
            )
            GLib.idle_add(
                self._on_flush_done,
                clear_gen,
                recent_gen,
                overflow_days,
                updated_older,
                err_kind,
            )

        try:
            self._saver.start(_job)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not start screentime save thread: %s", exc)

    def _on_flush_done(
        self,
        clear_gen: int,
        recent_gen: int,
        overflow_days: list[int],
        updated_older: Optional[TimeLog],
        err_kind: Optional[str],
    ) -> bool:
        self._saver.wait()
        self._apply_flush_result(
            clear_gen, recent_gen, overflow_days, updated_older, err_kind, allow_retry=True
        )
        return False

    def _apply_flush_result(
        self,
        clear_gen: int,
        recent_gen: int,
        overflow_days: list[int],
        updated_older: Optional[TimeLog],
        err_kind: Optional[str],
        *,
        allow_retry: bool,
    ) -> None:
        if clear_gen != self._clear_gen:
            return
        if err_kind == "sealed":
            if not self._sealed_warned:
                self._sealed_warned = True
                logger.warning("screentime save skipped (keyring locked)")
            return
        if err_kind is not None:
            return

        self._sealed_warned = False
        if self._edit_gen == recent_gen:
            self._dirty = False
        if overflow_days:
            for d_num in overflow_days:
                self._recent.days.pop(d_num, None)
        if self._older_loaded and updated_older is not None:
            self._older = updated_older
        if allow_retry and not self._stopped and self._flush_pending and self._dirty:
            self._flush_pending = False
            self._flush_logs(block=False)

    def _ensure_older_loaded(self) -> None:
        if self._older_loaded or self._older_loading:
            return
        if not self._span.needs_older(self._today):
            return
        self._older_loading = True
        self._older_seq += 1
        seq = self._older_seq
        clear_gen = self._clear_gen
        path = self._older_path

        def _work() -> tuple[Optional[TimeLog], bool]:
            try:
                raw = kept.try_load(path, dict, expected_type=dict)
            except kept.SealedFileError as exc:
                logger.warning("screentime-older.json is sealed and locked: %s", exc)
                return (None, True)
            except (OSError, ValueError) as exc:
                if kept.is_damaged(exc):
                    try:
                        kept.put_aside(path)
                    except OSError:
                        pass
                return (TimeLog(), False)
            return (TimeLog.from_dict(raw), False)

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or seq != self._older_seq or clear_gen != self._clear_gen:
                return
            self._older_loading = False
            if err is None and isinstance(result, tuple):
                loaded_log, locked = result
                if not locked and isinstance(loaded_log, TimeLog):
                    self._older = loaded_log
                    self._older_loaded = True
            self._refresh_ui()

        run_background(_work, _done)

    def _first_day(self) -> Optional[int]:
        days = [
            d
            for d in (
                self._recent.first_day(),
                self._older.first_day() if self._older else None,
            )
            if d is not None
        ]
        return min(days) if days else None

    def _total_in(self, start: int, end: int) -> int:
        total = self._recent.total_in(start, end)
        if self._older is not None:
            total += self._older.total_in(start, end)
        return total

    def _used_days_in(self, start: int, end: int) -> int:
        used_set: set[int] = set()
        for source in (self._recent, self._older):
            if source is None:
                continue
            for d_num, d_log in source.days.items():
                if start <= d_num <= end and sum(d_log.front.values()) > 0:
                    used_set.add(d_num)
        return len(used_set)

    # --- CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        pill_on = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1F)
        hover_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        danger_bg = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x33)

        css = f"""
        .pq-st-pill {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 13px;
            padding: 2px 9px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-st-pill:hover {{
            background-color: {hover_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-st-pill-on {{
            background-color: {pill_on.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-st-total {{
            color: {theme.text.to_css()};
            font-size: 22px;
            font-weight: 600;
        }}
        .pq-st-name {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-st-avg {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-st-chg {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-st-nav {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-st-nav:hover {{
            background-color: {hover_bg.to_css()};
        }}
        .pq-st-bin {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 10px;
            min-width: 24px;
            min-height: 24px;
            padding: 0;
        }}
        .pq-st-bin:hover {{
            background-color: {hover_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-st-bin-armed {{
            background-image: none;
            background-color: {danger_bg.to_css()};
            color: {DANGER.to_css()};
            border: none;
            border-radius: 12px;
            padding: 2px 10px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-st-app-name {{
            color: {theme.text.to_css()};
            font-size: 12px;
        }}
        .pq-st-app-time {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-family: monospace;
        }}
        .pq-st-app-behind {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
        }}
        .pq-st-bar trough {{
            background-color: {hover_bg.to_css()};
            border-radius: 2px;
            min-height: 3px;
        }}
        .pq-st-bar progress {{
            background-color: {theme.accent.to_css()};
            border-radius: 2px;
            min-height: 3px;
        }}
        .pq-st-empty-title {{
            color: {theme.text.to_css()};
            font-size: 13.5px;
            font-weight: 600;
        }}
        .pq-st-empty-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("screentime CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)

        # Left column: pills, total + bin, span nav, average/change, interactive chart
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        left.set_size_request(LEFT_WIDTH_PX, -1)
        left.set_hexpand(False)

        pills_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        self._pill_buttons: dict[str, Gtk.Button] = {}
        for key, label in (
            ("today", "Today"),
            ("week", "7 days"),
            ("month", "Month"),
            ("year", "Year"),
        ):
            btn = Gtk.Button(label=label)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-st-pill")
            btn.connect("clicked", self._on_pill_clicked, key)
            pills_row.pack_start(btn, True, True, 0)
            self._pill_buttons[key] = btn

        total_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._total_lbl = Gtk.Label(label="0m")
        self._total_lbl.get_style_context().add_class("pq-st-total")
        self._total_lbl.set_xalign(0.0)
        self._total_lbl.set_hexpand(True)
        self._clear_btn = Gtk.Button()
        self._clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._clear_btn.set_focus_on_click(False)
        self._clear_btn.connect("clicked", self._on_clear_clicked)
        total_row.pack_start(self._total_lbl, True, True, 0)
        total_row.pack_end(self._clear_btn, False, False, 0)

        nav_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._span_lbl = Gtk.Label()
        self._span_lbl.get_style_context().add_class("pq-st-name")
        self._span_lbl.set_xalign(0.0)
        self._span_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._prev_btn = Gtk.Button()
        self._prev_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._prev_btn.set_focus_on_click(False)
        self._prev_btn.get_style_context().add_class("pq-st-nav")
        self._prev_btn.set_image(
            Gtk.Image.new_from_icon_name("go-previous-symbolic", Gtk.IconSize.MENU)
        )
        self._prev_btn.connect("clicked", self._on_move, -1)
        self._next_btn = Gtk.Button()
        self._next_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._next_btn.set_focus_on_click(False)
        self._next_btn.get_style_context().add_class("pq-st-nav")
        self._next_btn.set_image(
            Gtk.Image.new_from_icon_name("go-next-symbolic", Gtk.IconSize.MENU)
        )
        self._next_btn.connect("clicked", self._on_move, 1)
        nav_row.pack_start(self._span_lbl, True, True, 0)
        nav_row.pack_end(self._next_btn, False, False, 0)
        nav_row.pack_end(self._prev_btn, False, False, 0)

        sum_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._avg_lbl = Gtk.Label()
        self._avg_lbl.get_style_context().add_class("pq-st-avg")
        self._avg_lbl.set_xalign(0.0)
        self._chg_lbl = Gtk.Label()
        self._chg_lbl.get_style_context().add_class("pq-st-chg")
        self._chg_lbl.set_xalign(1.0)
        sum_row.pack_start(self._avg_lbl, True, True, 0)
        sum_row.pack_end(self._chg_lbl, False, False, 0)

        self._chart_area = Gtk.DrawingArea()
        self._chart_area.set_vexpand(True)
        self._chart_area.set_size_request(LEFT_WIDTH_PX, 84)
        self._chart_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        self._chart_area.connect("draw", self._draw_chart)
        self._chart_area.connect("button-release-event", self._on_chart_click)
        self._chart_hits: list[tuple[tuple[float, float, float, float], str, int]] = []

        left.pack_start(pills_row, False, False, 0)
        left.pack_start(total_row, False, False, 0)
        left.pack_start(nav_row, False, False, 0)
        left.pack_start(sum_row, False, False, 0)
        left.pack_start(self._chart_area, True, True, 2)

        # Right column: scrollable apps list or empty message
        right_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        right_holder.set_hexpand(True)

        self._empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._empty_box.set_valign(Gtk.Align.CENTER)
        self._empty_box.set_halign(Gtk.Align.CENTER)
        self._empty_box.set_no_show_all(True)
        e_icon = Gtk.Image.new_from_icon_name(
            "preferences-system-time-symbolic", Gtk.IconSize.DIALOG
        )
        e_icon.set_pixel_size(28)
        e_icon.show()
        self._empty_title = Gtk.Label(label="Nothing counted here yet")
        self._empty_title.get_style_context().add_class("pq-st-empty-title")
        self._empty_title.show()
        self._empty_sub = Gtk.Label(label="Data stays locally on your PC.")
        self._empty_sub.get_style_context().add_class("pq-st-empty-sub")
        self._empty_sub.set_line_wrap(True)
        self._empty_sub.set_justify(Gtk.Justification.CENTER)
        self._empty_sub.show()
        self._empty_box.pack_start(e_icon, False, False, 2)
        self._empty_box.pack_start(self._empty_title, False, False, 0)
        self._empty_box.pack_start(self._empty_sub, False, False, 0)

        self._apps_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._apps_scroll = Gtk.ScrolledWindow()
        self._apps_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._apps_scroll.set_overlay_scrolling(True)
        self._apps_scroll.add(self._apps_box)
        self._apps_scroll.set_no_show_all(True)

        right_holder.pack_start(self._empty_box, True, True, 0)
        right_holder.pack_start(self._apps_scroll, True, True, 0)

        root.pack_start(left, False, False, 0)
        root.pack_start(right_holder, True, True, 0)

        self._apply_css()
        root.show_all()
        self._clear_armed_shown = None
        self._sync_clear_btn()
        return root

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        if not self._week_start_loaded:
            self._week_start = _detect_week_start()
            self._week_start_loaded = True
        if self._store_locked:
            self._try_unlock_recent()
        self._today = _today_num()
        self._span = Span.today(self._today)
        self._keep_days = self._configured_keep_days()
        self._enabled = self._configured_enabled()
        self._sync_polling()
        if self._icon_map is None:
            self._icon_map = _build_icon_map()
        self._theme_sig = None
        self._apps_sig = None
        self._apply_css()
        self._ensure_older_loaded()
        self._refresh_ui()
        self._ensure_tick_timer()

    def on_close(self) -> None:
        super().on_close()
        self._clear_armed_ms = None
        self._stop_tick_timer()
        self._flush_logs(block=False)
        # Free older history from memory while closed.
        self._older = None
        self._older_loaded = False
        self._older_loading = False
        self._older_seq += 1

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._keep_days = self._configured_keep_days()
            self._enabled = self._configured_enabled()
            self._sync_polling()
            self._theme_sig = None
            self._apply_css()
            if self._is_open:
                self._refresh_ui()

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_tick_timer()
        if self._poll_timer is not None:
            GLib.source_remove(self._poll_timer)
            self._poll_timer = None
        self._flush_logs(block=True)
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    def _ensure_tick_timer(self) -> None:
        self._stop_tick_timer()
        if not self._is_open or self._stopped:
            return
        interval = FAST_TICK_MS if self._clear_armed_ms is not None else TICK_MS
        self._tick_timer = GLib.timeout_add(interval, self._on_tick)

    def _stop_tick_timer(self) -> None:
        if self._tick_timer is not None:
            GLib.source_remove(self._tick_timer)
            self._tick_timer = None

    def _on_tick(self) -> bool:
        if not self._is_open or self._stopped:
            self._tick_timer = None
            return False
        new_today = _today_num()
        self._span = self._span.passed(self._today, new_today)
        self._today = new_today
        if self._clear_armed_ms is not None and not _clear_confirmed(
            self._clear_armed_ms, _tick_ms()
        ):
            self._clear_armed_ms = None
            self._sync_clear_btn()
            self._ensure_tick_timer()
        self._refresh_ui()
        return True

    # --- UI rendering ---

    def _sync_clear_btn(self) -> None:
        if self._widget is None:
            return
        armed = _clear_confirmed(self._clear_armed_ms, _tick_ms())
        if armed == self._clear_armed_shown:
            return
        self._clear_armed_shown = armed
        child = self._clear_btn.get_child()
        if child is not None:
            self._clear_btn.remove(child)
            child.destroy()
        ctx = self._clear_btn.get_style_context()
        if armed:
            ctx.remove_class("pq-st-bin")
            ctx.add_class("pq-st-bin-armed")
            self._clear_btn.set_tooltip_text("Click again to clear all history")
            self._clear_btn.add(Gtk.Label(label="Clear?"))
        else:
            ctx.remove_class("pq-st-bin-armed")
            ctx.add_class("pq-st-bin")
            self._clear_btn.set_tooltip_text("Clear screen time history")
            icon = Gtk.Image.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
            icon.set_pixel_size(12)
            self._clear_btn.add(icon)
        self._clear_btn.show_all()

    def _waiting_for_older(self) -> bool:
        return self._older_loading and self._span.needs_older(self._today)

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        is_today = self._span.is_today(self._today)
        for key, btn in self._pill_buttons.items():
            on = (key == "today" and is_today) or (
                not is_today and key == self._span.scale.value
            )
            ctx = btn.get_style_context()
            if on:
                ctx.add_class("pq-st-pill-on")
            else:
                ctx.remove_class("pq-st-pill-on")

        start, end = self._span.days_range()
        waiting = self._waiting_for_older()
        total_ms = 0 if waiting else self._total_in(start, end)
        self._total_lbl.set_text("…" if waiting else short_time_text(total_ms))
        self._span_lbl.set_text(self._span.label(self._today))

        first_day = self._first_day()
        self._prev_btn.set_sensitive(self._span.can_move(-1, first_day, self._today))
        self._next_btn.set_sensitive(self._span.can_move(1, first_day, self._today))

        # Daily average & comparison against prior period
        if waiting or self._span.day is not None:
            self._avg_lbl.set_text("")
            self._chg_lbl.set_text("")
        else:
            used_days = self._used_days_in(start, end)
            if used_days > 0:
                self._avg_lbl.set_text(f"{time_text(total_ms // used_days)} a day")
            else:
                self._avg_lbl.set_text("")

            comp = self._span.compared_ranges(self._today)
            if comp is not None and first_day is not None and first_day <= comp[1][0]:
                cur_range, prev_range = comp
                cur_days = max(1, cur_range[1] - cur_range[0] + 1)
                prev_days = max(1, prev_range[1] - prev_range[0] + 1)
                cur_avg = self._total_in(*cur_range) / float(cur_days)
                prev_avg = self._total_in(*prev_range) / float(prev_days)
                if prev_avg > 0.0:
                    pct = round(((cur_avg - prev_avg) / prev_avg) * 100.0)
                    self._chg_lbl.set_text(change_text(pct))
                else:
                    self._chg_lbl.set_text("")
            else:
                self._chg_lbl.set_text("")

        self._chart_area.queue_draw()
        self._refresh_apps(start, end, waiting)

    def _refresh_apps(self, start: int, end: int, waiting: bool) -> None:
        if waiting:
            self._apps_sig = None
            self._apps_scroll.hide()
            self._empty_box.hide()
            return

        apps = _merge_apps(self._recent, self._older, start, end)[:MAX_APPS_SHOWN]
        if not apps:
            self._apps_sig = ()
            _clear_children(self._apps_box)
            self._apps_scroll.hide()
            if self._store_locked:
                self._empty_title.set_text("History is locked")
                self._empty_sub.set_text("Unlock your keyring and reopen this tab to restore past days.")
            elif not self._xdotool_bin:
                self._empty_title.set_text("xdotool not found")
                self._empty_sub.set_text("Install xdotool to count active X11 app time.")
            elif not self._enabled:
                self._empty_title.set_text("Screen time is paused")
                self._empty_sub.set_text("Data stays locally on your PC.")
            else:
                self._empty_title.set_text("Nothing counted here yet")
                self._empty_sub.set_text("Data stays locally on your PC.")
            self._empty_box.show()
            return

        self._empty_box.hide()
        self._apps_scroll.show()

        peak = float(max(1, apps[0].front))
        sig = tuple(
            (a.name, time_text(a.front), time_text(a.behind), round((a.front / peak) * 100))
            for a in apps
        )
        if sig == self._apps_sig:
            return
        self._apps_sig = sig

        _clear_children(self._apps_box)

        for item in apps:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            icon_img = self._make_app_icon(item.name)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            col.set_hexpand(True)

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            name_lbl = Gtk.Label(label=item.name)
            name_lbl.get_style_context().add_class("pq-st-app-name")
            name_lbl.set_xalign(0.0)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            t_lbl = Gtk.Label(label=time_text(item.front))
            t_lbl.get_style_context().add_class("pq-st-app-time")
            t_lbl.set_xalign(1.0)
            top.pack_start(name_lbl, True, True, 0)
            top.pack_end(t_lbl, False, False, 0)

            bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            bar = Gtk.ProgressBar()
            bar.get_style_context().add_class("pq-st-bar")
            bar.set_fraction(max(0.02, min(1.0, item.front / peak)))
            bar.set_valign(Gtk.Align.CENTER)
            bar.set_hexpand(True)
            bottom.pack_start(bar, True, True, 0)
            if item.behind >= MINUTE_MS:
                bg_lbl = Gtk.Label(label=f"+{time_text(item.behind)} background")
                bg_lbl.get_style_context().add_class("pq-st-app-behind")
                bottom.pack_end(bg_lbl, False, False, 0)

            col.pack_start(top, False, False, 0)
            col.pack_start(bottom, False, False, 0)
            row.pack_start(icon_img, False, False, 0)
            row.pack_start(col, True, True, 0)
            self._apps_box.pack_start(row, False, False, 0)

        self._apps_box.show_all()

    def _make_app_icon(self, app_name: str) -> Gtk.Image:
        if self._icon_map is not None:
            low = app_name.lower()
            candidates = (low, low.replace(" ", "-"), low.rsplit(".", 1)[-1])
            for cand in candidates:
                gicon = self._icon_map.get(cand)
                if gicon is not None:
                    img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.MENU)
                    img.set_pixel_size(18)
                    return img
        img = Gtk.Image.new_from_icon_name(
            "application-x-executable-symbolic", Gtk.IconSize.MENU
        )
        img.set_pixel_size(18)
        return img

    # --- Cairo charts ---

    def _draw_chart(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        self._chart_hits = []
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        if w <= 20.0 or h <= 20.0:
            return False

        theme = self._theme()
        if self._span.scale is Scale.WEEK:
            self._draw_week_chart(cr, w, h, theme)
        elif self._span.scale is Scale.MONTH:
            self._draw_month_chart(cr, w, h, theme)
        else:
            self._draw_year_chart(cr, w, h, theme)
        return False

    def _draw_week_chart(
        self,
        cr: cairo.Context,
        w: float,
        h: float,
        theme: config_mod.Theme,
    ) -> None:
        start, end = self._span.chart_range()
        p_start, p_end = self._span.days_range()
        days = list(range(start, end + 1))
        totals = [self._total_in(d, d) for d in days]
        peak = max(1, *totals)

        label_h = 16.0
        room = max(8.0, h - label_h - 4.0)
        cell_w = w / 7.0
        bar_w = min(18.0, cell_w - 6.0)

        for idx, (d_num, ms) in enumerate(zip(days, totals)):
            cx = idx * cell_w
            bh = max(3.0, (ms / float(peak)) * room)
            bx = cx + (cell_w - bar_w) / 2.0
            by = room - bh
            on = p_start <= d_num <= p_end

            self._rounded_rect(cr, bx, by, bar_w, bh, min(bar_w / 3.0, bh / 2.0))
            if ms == 0:
                cr.set_source_rgba(
                    theme.text.r / 255.0,
                    theme.text.g / 255.0,
                    theme.text.b / 255.0,
                    0x1C / 255.0,
                )
            elif on:
                cr.set_source_rgba(
                    theme.accent.r / 255.0,
                    theme.accent.g / 255.0,
                    theme.accent.b / 255.0,
                    1.0,
                )
            else:
                cr.set_source_rgba(
                    theme.text.r / 255.0,
                    theme.text.g / 255.0,
                    theme.text.b / 255.0,
                    0x40 / 255.0,
                )
            cr.fill()

            lbl = _day_from_num(d_num).strftime("%a")[:3]
            cr.select_font_face(
                "Sans",
                cairo.FONT_SLANT_NORMAL,
                cairo.FONT_WEIGHT_BOLD if on else cairo.FONT_WEIGHT_NORMAL,
            )
            cr.set_font_size(10.0)
            ext = cr.text_extents(lbl)
            col = theme.text if on else theme.subtext
            cr.set_source_rgba(col.r / 255.0, col.g / 255.0, col.b / 255.0, col.a / 255.0)
            cr.move_to(cx + (cell_w - ext.x_advance) / 2.0, h - 3.0)
            cr.show_text(lbl)

            if d_num <= self._today:
                self._chart_hits.append(((cx, 0.0, cell_w, h), "day", d_num))

    def _draw_month_chart(
        self,
        cr: cairo.Context,
        w: float,
        h: float,
        theme: config_mod.Theme,
    ) -> None:
        year, month = self._span.month_tuple()
        start, end = _month_range(year, month)
        first_date = _day_from_num(start)
        lead = (first_date.weekday() - self._week_start) % 7
        n_days = end - start + 1
        weeks = max(4, (lead + n_days + 6) // 7)

        dow_h = 13.0
        cw = w / 7.0
        ch = max(10.0, (h - dow_h - 2.0) / float(weeks))

        # Weekday headers
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(9.5)
        dow_start = first_date - timedelta(days=lead)
        for col in range(7):
            lbl = (dow_start + timedelta(days=col)).strftime("%a")[:2]
            ext = cr.text_extents(lbl)
            cr.set_source_rgba(
                theme.subtext.r / 255.0,
                theme.subtext.g / 255.0,
                theme.subtext.b / 255.0,
                theme.subtext.a / 255.0,
            )
            cr.move_to(col * cw + (cw - ext.x_advance) / 2.0, 10.0)
            cr.show_text(lbl)

        totals = [self._total_in(d, d) for d in range(start, end + 1)]
        peak = max(1, *totals)
        for offset, ms in enumerate(totals):
            d_num = start + offset
            idx = lead + offset
            cx = (idx % 7) * cw
            cy = dow_h + 2.0 + (idx // 7) * ch
            mx, my, mw, mh = cx + 1.0, cy + 1.0, cw - 2.0, ch - 2.0

            self._rounded_rect(cr, mx, my, mw, mh, 4.0)
            if ms > 0:
                alpha = heat_strength(ms, peak)
                cr.set_source_rgba(
                    theme.accent.r / 255.0,
                    theme.accent.g / 255.0,
                    theme.accent.b / 255.0,
                    alpha / 255.0,
                )
                cr.fill()
                ink = heat_ink(theme.accent, alpha, theme.text)
            elif d_num <= self._today:
                cr.set_source_rgba(
                    theme.text.r / 255.0,
                    theme.text.g / 255.0,
                    theme.text.b / 255.0,
                    0x10 / 255.0,
                )
                cr.fill()
                ink = theme.subtext
            else:
                ink = Rgba(theme.subtext.r, theme.subtext.g, theme.subtext.b, theme.subtext.a // 2)

            if self._span.day == d_num:
                self._rounded_rect(cr, mx, my, mw, mh, 4.0)
                cr.set_source_rgba(
                    theme.text.r / 255.0,
                    theme.text.g / 255.0,
                    theme.text.b / 255.0,
                    1.0,
                )
                cr.set_line_width(1.4)
                cr.stroke()

            txt = str(offset + 1)
            bold = d_num == self._today or self._span.day == d_num
            cr.select_font_face(
                "Sans",
                cairo.FONT_SLANT_NORMAL,
                cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL,
            )
            cr.set_font_size(9.5)
            ext = cr.text_extents(txt)
            cr.set_source_rgba(ink.r / 255.0, ink.g / 255.0, ink.b / 255.0, ink.a / 255.0)
            cr.move_to(cx + (cw - ext.x_advance) / 2.0, cy + ch / 2.0 + ext.height / 2.0)
            cr.show_text(txt)

            if d_num <= self._today:
                self._chart_hits.append(((cx, cy, cw, ch), "day", d_num))

    def _draw_year_chart(
        self,
        cr: cairo.Context,
        w: float,
        h: float,
        theme: config_mod.Theme,
    ) -> None:
        year, _ = self._span.month_tuple()
        month_ranges = [_month_range(year, m) for m in range(1, 13)]
        totals = [self._total_in(r_start, r_end) for r_start, r_end in month_ranges]
        peak = max(1, *totals)
        label_h = 16.0
        room = max(8.0, h - label_h - 4.0)
        cell_w = w / 12.0
        bar_w = min(11.0, cell_w - 4.0)

        for idx, ms in enumerate(totals):
            m = idx + 1
            m_start = month_ranges[idx][0]
            cx = idx * cell_w
            bh = max(3.0, (ms / float(peak)) * room)
            bx = cx + (cell_w - bar_w) / 2.0
            by = room - bh

            if m_start <= self._today or ms > 0:
                self._rounded_rect(cr, bx, by, bar_w, bh, min(bar_w / 3.0, bh / 2.0))
                if ms == 0:
                    cr.set_source_rgba(
                        theme.text.r / 255.0,
                        theme.text.g / 255.0,
                        theme.text.b / 255.0,
                        0x1C / 255.0,
                    )
                else:
                    cr.set_source_rgba(
                        theme.accent.r / 255.0,
                        theme.accent.g / 255.0,
                        theme.accent.b / 255.0,
                        1.0,
                    )
                cr.fill()

            if idx % 3 == 0:
                lbl = date(year, m, 1).strftime("%b")
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(10.0)
                alpha_scale = 1.0 if m_start <= self._today else 0.5
                cr.set_source_rgba(
                    theme.subtext.r / 255.0,
                    theme.subtext.g / 255.0,
                    theme.subtext.b / 255.0,
                    (theme.subtext.a / 255.0) * alpha_scale,
                )
                cr.move_to(bx, h - 3.0)
                cr.show_text(lbl)

            if m_start <= self._today:
                self._chart_hits.append(((cx, 0.0, cell_w, h), "month", year * 12 + (m - 1)))

    @staticmethod
    def _rounded_rect(
        cr: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float,
    ) -> None:
        r = max(0.0, min(radius, w / 2.0, h / 2.0))
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
        cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
        cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
        cr.close_path()

    # --- UI callbacks ---

    def _on_pill_clicked(self, _button: Gtk.Button, key: str) -> None:
        if key == "today":
            self._span = Span.today(self._today)
        elif key == "week":
            self._span = self._span.scaled(Scale.WEEK, self._today)
        elif key == "month":
            self._span = self._span.scaled(Scale.MONTH, self._today)
        elif key == "year":
            self._span = self._span.scaled(Scale.YEAR, self._today)
        self._apps_sig = None
        self._ensure_older_loaded()
        self._refresh_ui()

    def _on_move(self, _button: Gtk.Button, delta: int) -> None:
        if not self._span.can_move(delta, self._first_day(), self._today):
            return
        self._span = self._span.moved(delta, self._today)
        self._apps_sig = None
        self._ensure_older_loaded()
        self._refresh_ui()

    def _on_chart_click(self, _widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        for (x, y, w, h), kind, value in self._chart_hits:
            if x <= event.x <= x + w and y <= event.y <= y + h:
                if kind == "day":
                    if value == self._today and self._span.is_today(self._today):
                        return True
                    if self._span.day == value:
                        self._span = Span(
                            scale=self._span.scale,
                            anchor_day=self._span.anchor_day,
                            day=None,
                        )
                    else:
                        self._span = self._span.picked(value)
                elif kind == "month":
                    year, month_zero = divmod(value, 12)
                    self._span = Span.of_month(year, month_zero + 1)
                self._apps_sig = None
                self._ensure_older_loaded()
                self._refresh_ui()
                return True
        return False

    def _on_clear_clicked(self, _button: Gtk.Button) -> None:
        now = _tick_ms()
        if not _clear_confirmed(self._clear_armed_ms, now):
            self._clear_armed_ms = now
            self._sync_clear_btn()
            self._ensure_tick_timer()
            return

        self._clear_armed_ms = None
        self._clear_gen += 1
        self._recent = TimeLog()
        self._older = None
        self._older_loaded = False
        self._older_loading = False
        self._older_seq += 1
        self._store_locked = False
        self._dirty = False
        self._flush_pending = False
        self._last_wid = None
        self._last_app = None
        self._sealed_warned = False

        recent_path = self._recent_path
        older_path = self._older_path

        def _unlink_job() -> None:
            for path in (recent_path, older_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            self._saver.start(_unlink_job)
        except Exception:  # noqa: BLE001
            _unlink_job()

        self._span = Span.today(self._today)
        self._apps_sig = None
        self._sync_clear_btn()
        self._refresh_ui()
        self._ensure_tick_timer()
