"""Calendar panel: selected day reminders, natural time parsing, and month grid."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
import logging
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from pillqube.app import PopupKind, StripIndicator
from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import DATA_DIR, PanelId
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

REMINDERS_FILENAME = "reminders.json"
MAX_REMINDERS = 200
DAY_MIN = 1440
DEFAULT_REMINDER_TIME = (9, 0)  # 09:00 when only a future date/day word is given
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_MIN_DATE_ORD = date.min.toordinal()
_MAX_DATE_ORD = date.max.toordinal()
_FIRST_MONTH_NUM = 1990 * 12
_LAST_MONTH_NUM = 2060 * 12 + 11
_MAX_TIMER_SLEEP_S = 3600
_MAX_DOTS = 3

DAY_COL_WIDTH_PX = 196
ON_ACCENT_DARK = Rgba(0x10, 0x10, 0x12, 0xFF)
ON_ACCENT_LIGHT = Rgba(0xFF, 0xFF, 0xFF, 0xFF)
MISSED_COLOUR = Rgba(0xFF, 0xC4, 0x4D, 0xFF)

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_TIME_SUFFIX = (
    r"(?:\s+(?:at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
    r"|(\d{1,2}):(\d{2})\s*(am|pm)?"
    r"|(\d{1,2})\s*(am|pm)))?"
)
_WEEKDAY_ALT = "|".join(_WEEKDAYS.keys())
_MONTH_ALT = "|".join(_MONTHS.keys())

_RE_RELATIVE = re.compile(
    r"\bin\s+(\d+)\s+(min(?:ute)?s?|hrs?|hours?|days?|weeks?)$",
    re.IGNORECASE,
)
_RE_ISO_DATE = re.compile(
    rf"\b(\d{{4}})-(\d{{2}})-(\d{{2}}){_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})\s+({_MONTH_ALT})(?:\s+(\d{{4}}))?{_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_MONTH_DAY = re.compile(
    rf"\b({_MONTH_ALT})\s+(\d{{1,2}})(?:\s+(\d{{4}}))?{_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_DAY_WORD = re.compile(
    rf"\b(today|tomorrow|tmr|tmrw|next\s+week"
    rf"|next\s+(?:{_WEEKDAY_ALT})"
    rf"|(?:this\s+)?(?:{_WEEKDAY_ALT})){_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_TIME_ONLY = re.compile(
    r"(?:\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
    r"|\b(\d{1,2}):(\d{2})\s*(am|pm)?"
    r"|\b(\d{1,2})\s*(am|pm))$",
    re.IGNORECASE,
)
_RE_TRAILING_PREP = re.compile(r"(?:\s+(?:on|by|for|at|due))+$", re.IGNORECASE)


# --- Domain types ---


class Why(str, Enum):
    NO_TIME = "no_time"
    PAST = "past"


@dataclass
class Reminder:
    """Single reminder stored in ``reminders.json``."""

    what: str
    at: int  # local minutes since 1970-01-01 00:00
    said: bool = False
    seen: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "what": self.what,
            "at": int(self.at),
            "said": bool(self.said),
            "seen": bool(self.seen),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Reminder]:
        if not isinstance(raw, dict):
            return None
        what = raw.get("what")
        at = raw.get("at")
        if not isinstance(what, str) or not what.strip():
            return None
        if isinstance(at, bool) or not isinstance(at, int):
            return None
        said = raw.get("said", False)
        seen = raw.get("seen", False)
        return cls(
            what=what.strip(),
            at=at,
            said=bool(said) if isinstance(said, bool) else False,
            seen=bool(seen) if isinstance(seen, bool) else False,
        )


@dataclass(frozen=True)
class CalendarEvent:
    """Optional external calendar event (used if an iCal provider is attached)."""

    title: str
    start: int  # local minutes since 1970-01-01 00:00
    end: int
    all_day: bool = False
    colour: Rgba = Rgba(0x2B, 0xE4, 0xEA, 0xFF)


EventsProvider = Callable[[date], list[CalendarEvent]]


# --- Pure date & formatting helpers ---


def day_number(d: date) -> int:
    return d.toordinal() - _EPOCH_ORDINAL


def day_from_number(num: int) -> Optional[date]:
    ordinal = _EPOCH_ORDINAL + num
    if ordinal < _MIN_DATE_ORD or ordinal > _MAX_DATE_ORD:
        return None
    return date.fromordinal(ordinal)


def _minutes_from_datetime(dt: datetime) -> int:
    return day_number(dt.date()) * DAY_MIN + dt.hour * 60 + dt.minute


def now_local_minutes() -> int:
    return _minutes_from_datetime(datetime.now())


def month_number(year: int, month: int) -> int:
    return year * 12 + (month - 1)


def month_from(num: int) -> tuple[int, int]:
    clamped = max(_FIRST_MONTH_NUM, min(_LAST_MONTH_NUM, num))
    year, month_zero = divmod(clamped, 12)
    return (year, month_zero + 1)


def move_month(year: int, month: int, delta: int) -> tuple[int, int]:
    return month_from(month_number(year, month) + delta)


def month_grid(year: int, month: int, first_weekday: int = 0) -> list[date]:
    """Return 42 consecutive dates (6 weeks × 7 days) covering ``(year, month)``."""
    first = date(year, month, 1)
    lead = (first.weekday() - first_weekday) % 7
    start = first - timedelta(days=lead)
    return [start + timedelta(days=offset) for offset in range(42)]


def distance_text(picked: date, today: date) -> str:
    diff = (picked - today).days
    if diff == 0:
        return "Today"
    if diff == 1:
        return "Tomorrow"
    if diff == -1:
        return "Yesterday"
    if diff > 1:
        return f"In {diff} days"
    return f"{-diff} days ago"


def time_of_day(minute_of_day: int) -> str:
    clamped = max(0, min(DAY_MIN - 1, minute_of_day))
    hour, minute = divmod(clamped, 60)
    return f"{hour:02d}:{minute:02d}"


def when_text(at_min: int, now_min: int) -> str:
    """Format a reminder timestamp relative to ``now_min``."""
    target_day = at_min // DAY_MIN
    tod = at_min % DAY_MIN
    now_day = now_min // DAY_MIN
    target_date = day_from_number(target_day)
    now_date = day_from_number(now_day)
    if target_date is None or now_date is None:
        return time_of_day(tod)

    diff = target_day - now_day
    if diff == 0:
        day_label = "Today"
    elif diff == 1:
        day_label = "Tomorrow"
    elif diff == -1:
        day_label = "Yesterday"
    elif 2 <= diff <= 6:
        day_label = target_date.strftime("%A")
    elif target_date.year == now_date.year:
        day_label = f"{target_date.day} {target_date.strftime('%b')}"
    else:
        day_label = f"{target_date.day} {target_date.strftime('%b')} {target_date.year}"
    return f"{day_label} {time_of_day(tod)}"


def event_time_text(event: CalendarEvent, day: date) -> str:
    if event.all_day:
        return "All day"
    midnight = day_number(day) * DAY_MIN
    if event.start < midnight:
        end_tod = max(0, min(DAY_MIN - 1, event.end - midnight))
        return f"Until {time_of_day(end_tod)}"
    return time_of_day(event.start - midnight)


def on_accent(colour: Rgba) -> Rgba:
    """Return dark or light ink with stronger contrast over ``colour``."""
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return ON_ACCENT_DARK if lum > 140.0 else ON_ACCENT_LIGHT


def detect_week_start() -> int:
    """Detect locale's first weekday (0=Monday .. 6=Sunday), defaulting to Monday."""
    try:
        proc = subprocess.run(
            ["locale", "first_weekday"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw.isdigit():
                glibc_val = int(raw)
                if 1 <= glibc_val <= 7:
                    return (glibc_val - 2) % 7
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        pass
    return 0


# --- Natural-language reminder parser ---


def _parse_time_tuple(groups: tuple[Optional[str], ...]) -> Optional[tuple[int, int]]:
    h_str: Optional[str] = None
    m_str: Optional[str] = None
    ampm: Optional[str] = None
    if groups[0] is not None:
        h_str, m_str, ampm = groups[0], groups[1], groups[2]
    elif groups[3] is not None:
        h_str, m_str, ampm = groups[3], groups[4], groups[5]
    elif groups[6] is not None:
        h_str, m_str, ampm = groups[6], None, groups[7]
    else:
        return None

    hour = int(h_str)
    minute = int(m_str) if m_str is not None else 0
    if not (0 <= minute < 60):
        return None
    if ampm is not None:
        if not (1 <= hour <= 12):
            return None
        if ampm.lower() == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif not (0 <= hour <= 23):
        return None
    return (hour, minute)


def _clean_what(prefix: str) -> str:
    stripped = _RE_TRAILING_PREP.sub("", prefix.strip()).strip(" ,;-–—")
    if not stripped:
        return ""
    if stripped[0].islower() and not (len(stripped) > 1 and stripped[1].isupper()):
        return stripped[0].upper() + stripped[1:]
    return stripped


def _make_at(target_day_idx: int, time_pair: Optional[tuple[int, int]]) -> Optional[int]:
    if day_from_number(target_day_idx) is None:
        return None
    hour, minute = time_pair if time_pair is not None else DEFAULT_REMINDER_TIME
    return target_day_idx * DAY_MIN + hour * 60 + minute


def _resolve_day_month(
    base_date: date,
    month: int,
    day: int,
    year_str: Optional[str],
) -> Optional[int]:
    try:
        if year_str is not None:
            target = date(int(year_str), month, day)
        else:
            target = date(base_date.year, month, day)
            if target < base_date:
                target = date(base_date.year + 1, month, day)
    except ValueError:
        return None
    return day_number(target)


def _resolve_day_word(base_date: date, phrase: str) -> Optional[int]:
    lower = " ".join(phrase.lower().split())
    base_idx = day_number(base_date)
    if lower == "today":
        return base_idx
    if lower in ("tomorrow", "tmr", "tmrw"):
        return base_idx + 1
    if lower == "next week":
        return base_idx + 7

    cur_wd = base_date.weekday()
    if lower.startswith("next "):
        wd = _WEEKDAYS.get(lower[5:].strip())
        if wd is None:
            return None
        return base_idx + (7 - cur_wd) + wd

    if lower.startswith("this "):
        lower = lower[5:].strip()
    wd = _WEEKDAYS.get(lower)
    if wd is None:
        return None
    ahead = (wd - cur_wd) % 7
    if ahead == 0:
        ahead = 7
    return base_idx + ahead


def _finalize(
    title: str,
    at_min: Optional[int],
    now_min: int,
) -> tuple[Optional[tuple[str, int]], Optional[Why]]:
    if not title or at_min is None:
        return (None, Why.NO_TIME)
    if at_min <= now_min:
        return (None, Why.PAST)
    return ((title, at_min), None)


def parse_reminder(
    raw: str,
    picked: date,
    now_min: int,
) -> tuple[Optional[tuple[str, int]], Optional[Why]]:
    """Parse reminder text relative to ``picked`` day and ``now_min``.

    Returns ``((what, at_min), None)`` on success, or ``(None, Why)`` otherwise.
    """
    cleaned = " ".join(raw.split())
    if not cleaned:
        return (None, Why.NO_TIME)

    now_date = day_from_number(now_min // DAY_MIN) or picked
    picked_idx = day_number(picked)

    match = _RE_RELATIVE.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        amount = int(match.group(1))
        unit = match.group(2).lower()
        if title and amount > 0:
            if unit.startswith("min"):
                delta = amount
            elif unit.startswith(("hr", "hour")):
                delta = amount * 60
            elif unit.startswith("day"):
                delta = amount * DAY_MIN
            else:
                delta = amount * 7 * DAY_MIN
            target = now_min + delta
            if day_from_number(target // DAY_MIN) is not None:
                return _finalize(title, target, now_min)

    match = _RE_ISO_DATE.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        if title:
            try:
                target_date = date(
                    int(match.group(1)), int(match.group(2)), int(match.group(3))
                )
            except ValueError:
                target_date = None
            if target_date is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    return _finalize(title, _make_at(day_number(target_date), time_pair), now_min)

    match = _RE_DAY_MONTH.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        if title:
            day_idx = _resolve_day_month(
                now_date,
                _MONTHS[match.group(2).lower()],
                int(match.group(1)),
                match.group(3),
            )
            if day_idx is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    return _finalize(title, _make_at(day_idx, time_pair), now_min)

    match = _RE_MONTH_DAY.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        if title:
            day_idx = _resolve_day_month(
                now_date,
                _MONTHS[match.group(1).lower()],
                int(match.group(2)),
                match.group(3),
            )
            if day_idx is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    return _finalize(title, _make_at(day_idx, time_pair), now_min)

    match = _RE_DAY_WORD.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        if title:
            day_idx = _resolve_day_word(now_date, match.group(1))
            if day_idx is not None:
                time_groups = match.groups()[1:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    return _finalize(title, _make_at(day_idx, time_pair), now_min)

    match = _RE_TIME_ONLY.search(cleaned)
    if match is not None:
        title = _clean_what(cleaned[: match.start()])
        if title:
            time_pair = _parse_time_tuple(match.groups())
            if time_pair is not None:
                return _finalize(title, _make_at(picked_idx, time_pair), now_min)

    return (None, Why.NO_TIME)


# --- Persistent reminder store ---


class Reminders:
    """File-backed sorted reminder store saved atomically via ``kept``."""

    def __init__(self, path: Optional[Path] = None, items: Optional[list[Reminder]] = None) -> None:
        self._path = path
        self.items: list[Reminder] = list(items) if items is not None else []
        self._sort()

    @classmethod
    def load(cls, path: Path) -> Reminders:
        raw = kept.load(path, list, expected_type=list)
        loaded: list[Reminder] = []
        for entry in raw:
            rem = Reminder.from_dict(entry)
            if rem is not None:
                loaded.append(rem)
        return cls(path=path, items=loaded[:MAX_REMINDERS])

    def _sort(self) -> None:
        self.items.sort(key=lambda r: (r.at, r.what.lower()))

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            kept.save(self._path, [r.to_dict() for r in self.items])
        except Exception as exc:  # noqa: BLE001
            logger.debug("keeping reminders failed: %s", exc)

    def add(self, what: str, at: int) -> bool:
        cleaned = " ".join(what.split())
        if not cleaned or len(self.items) >= MAX_REMINDERS:
            return False
        if any(r.at == at and r.what == cleaned for r in self.items):
            return False
        self.items.append(Reminder(what=cleaned, at=int(at), said=False, seen=False))
        self._sort()
        self._save()
        return True

    def remove(self, at: int, what: str) -> bool:
        before = len(self.items)
        self.items = [r for r in self.items if not (r.at == at and r.what == what)]
        if len(self.items) != before:
            self._save()
            return True
        return False

    def on_day(self, day: date) -> list[Reminder]:
        start = day_number(day) * DAY_MIN
        end = start + DAY_MIN
        return [r for r in self.items if start <= r.at < end]

    def earliest_unsaid(self) -> Optional[Reminder]:
        for rem in self.items:
            if not rem.said:
                return rem
        return None

    def next_upcoming(self, now_min: int) -> Optional[Reminder]:
        for rem in self.items:
            if not rem.said and rem.at >= now_min:
                return rem
        return self.earliest_unsaid()

    def take_due(self, now_min: int) -> list[Reminder]:
        due: list[Reminder] = []
        for rem in self.items:
            if not rem.said and rem.at <= now_min:
                rem.said = True
                due.append(rem)
        if due:
            self._save()
        return due

    def see(self) -> bool:
        changed = False
        for rem in self.items:
            if rem.said and not rem.seen:
                rem.seen = True
                changed = True
        if changed:
            self._save()
        return changed

    def unseen_count(self) -> int:
        return sum(1 for r in self.items if r.said and not r.seen)


# --- Calendar Panel ---


class CalendarPanel(BasePanel):
    """GTK 3 Calendar tab with background reminder wakeups and scrollable month grid."""

    panel_id = PanelId.CALENDAR

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        today = date.today()
        self._year: int = today.year
        self._month: int = today.month
        self._picked: date = today
        self._last_today: date = today
        self._week_start: int = 0
        self._wheel_accum: float = 0.0
        self._entry_focused: bool = False
        self._stopped: bool = False

        self._events_provider: Optional[EventsProvider] = None
        self._reminders: Reminders = Reminders.load(DATA_DIR / REMINDERS_FILENAME)

        self._due_timer: Optional[int] = None
        self._clock_timer: Optional[int] = None
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._grid_sig: Optional[tuple[Any, ...]] = None
        self._list_sig: Optional[tuple[Any, ...]] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

        # Wait for reminders from startup, only while unsaid reminders exist.
        self._arm_due_timer()

    def set_events_provider(self, provider: Optional[EventsProvider]) -> None:
        """Attach an optional callback supplying external ``CalendarEvent`` items per day."""
        self._events_provider = provider
        self._grid_sig = None
        self._list_sig = None
        self._refresh_ui()

    def _events_on(self, day: date) -> list[CalendarEvent]:
        if self._events_provider is None:
            return []
        try:
            return list(self._events_provider(day))
        except Exception as exc:  # noqa: BLE001
            logger.debug("calendar events lookup failed: %s", exc)
            return []

    # --- Theme & CSS ---

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        accent_ink = on_accent(theme.accent)
        pill_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1F)
        write_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x17)
        write_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        picked_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2E)
        hover_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x18)
        dim_other = Rgba(theme.subtext.r, theme.subtext.g, theme.subtext.b, theme.subtext.a // 2)

        css = f"""
        .pq-cal-day-num {{
            color: {theme.text.to_css()};
            font-size: 36px;
            font-weight: 600;
        }}
        .pq-cal-weekday {{
            color: {theme.accent.to_css()};
            font-size: 13.5px;
            font-weight: 600;
        }}
        .pq-cal-meta {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-cal-clock {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
            font-family: monospace;
        }}
        .pq-cal-empty {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-cal-next-title {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-cal-next-what {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
        }}
        .pq-cal-rem-time {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
            font-weight: 600;
            font-family: monospace;
        }}
        .pq-cal-rem-time-said {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-weight: 600;
            font-family: monospace;
        }}
        .pq-cal-rem-text {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
        }}
        .pq-cal-rem-text-said {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-cal-bell-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-cal-done-icon {{
            color: {theme.subtext.to_css()};
        }}
        .pq-cal-rm-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 6px;
            min-width: 20px;
            min-height: 20px;
            padding: 0;
        }}
        .pq-cal-rm-btn:hover {{
            background-color: {hover_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-cal-write {{
            background-color: {write_bg.to_css()};
            border-radius: 15px;
            padding: 1px 10px 1px 9px;
            min-height: 28px;
        }}
        .pq-cal-write-active {{
            background-color: {write_active.to_css()};
        }}
        .pq-cal-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 12px;
            padding: 0;
            min-height: 22px;
        }}
        .pq-cal-hint-ok {{
            color: {theme.accent.to_css()};
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-cal-hint-dim {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
            font-weight: 600;
        }}
        .pq-cal-month-title {{
            color: {theme.text.to_css()};
            font-size: 13.5px;
            font-weight: 600;
        }}
        .pq-cal-nav-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 8px;
            min-width: 24px;
            min-height: 24px;
            padding: 0;
        }}
        .pq-cal-nav-btn:hover {{
            background-color: {hover_bg.to_css()};
        }}
        .pq-cal-today-btn {{
            background-image: none;
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 11px;
            padding: 2px 10px;
            font-size: 11px;
            font-weight: 600;
            min-height: 22px;
        }}
        .pq-cal-today-btn:hover {{
            background-color: {picked_bg.to_css()};
        }}
        .pq-cal-dow {{
            color: {theme.subtext.to_css()};
            font-size: 10px;
            font-weight: 600;
        }}
        .pq-cal-day {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 11px;
            font-size: 11px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-cal-day:hover {{
            background-color: {hover_bg.to_css()};
        }}
        .pq-cal-day-dim {{
            color: {dim_other.to_css()};
        }}
        .pq-cal-day-picked {{
            background-color: {picked_bg.to_css()};
            color: {theme.text.to_css()};
            font-weight: 700;
        }}
        .pq-cal-day-today {{
            background-color: {theme.accent.to_css()};
            color: {accent_ink.to_css()};
            font-weight: 700;
        }}
        .pq-cal-day-today:hover {{
            background-color: {theme.accent.to_css()};
        }}
        .pq-cal-dot {{
            border-radius: 2px;
            min-width: 3px;
            min-height: 3px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("calendar CSS update failed: %s", exc)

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

        # Left column: picked day + reminders + quick-add box
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        left.set_size_request(DAY_COL_WIDTH_PX, -1)
        left.set_hexpand(False)

        day_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._day_num_lbl = Gtk.Label()
        self._day_num_lbl.get_style_context().add_class("pq-cal-day-num")
        self._day_num_lbl.set_valign(Gtk.Align.CENTER)

        day_side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        day_side.set_valign(Gtk.Align.CENTER)
        self._weekday_lbl = Gtk.Label()
        self._weekday_lbl.get_style_context().add_class("pq-cal-weekday")
        self._weekday_lbl.set_xalign(0.0)
        self._meta_lbl = Gtk.Label()
        self._meta_lbl.get_style_context().add_class("pq-cal-meta")
        self._meta_lbl.set_xalign(0.0)
        self._meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._clock_lbl = Gtk.Label()
        self._clock_lbl.get_style_context().add_class("pq-cal-clock")
        self._clock_lbl.set_xalign(0.0)
        day_side.pack_start(self._weekday_lbl, False, False, 0)
        day_side.pack_start(self._meta_lbl, False, False, 0)
        day_side.pack_start(self._clock_lbl, False, False, 0)

        day_head.pack_start(self._day_num_lbl, False, False, 0)
        day_head.pack_start(day_side, True, True, 0)

        # Reminders / events body
        self._empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._empty_box.set_no_show_all(True)
        empty_lbl = Gtk.Label(label="Nothing on this day")
        empty_lbl.get_style_context().add_class("pq-cal-empty")
        empty_lbl.set_xalign(0.0)
        empty_lbl.show()
        self._next_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        self._next_box.set_margin_top(6)
        self._next_box.set_no_show_all(True)
        self._next_when_lbl = Gtk.Label()
        self._next_when_lbl.get_style_context().add_class("pq-cal-next-title")
        self._next_when_lbl.set_xalign(0.0)
        self._next_when_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._next_when_lbl.show()
        self._next_what_lbl = Gtk.Label()
        self._next_what_lbl.get_style_context().add_class("pq-cal-next-what")
        self._next_what_lbl.set_xalign(0.0)
        self._next_what_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._next_what_lbl.show()
        self._next_box.pack_start(self._next_when_lbl, False, False, 0)
        self._next_box.pack_start(self._next_what_lbl, False, False, 0)
        self._empty_box.pack_start(empty_lbl, False, False, 0)
        self._empty_box.pack_start(self._next_box, False, False, 0)

        self._rem_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._rem_scroll = Gtk.ScrolledWindow()
        self._rem_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._rem_scroll.set_overlay_scrolling(True)
        self._rem_scroll.add(self._rem_list_box)
        self._rem_scroll.set_no_show_all(True)

        body_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body_holder.set_vexpand(True)
        body_holder.pack_start(self._empty_box, True, True, 2)
        body_holder.pack_start(self._rem_scroll, True, True, 2)

        # Live parsing hint above the input pill
        self._hint_lbl = Gtk.Label()
        self._hint_lbl.set_xalign(0.0)
        self._hint_lbl.set_margin_start(6)
        self._hint_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._hint_lbl.set_no_show_all(True)

        # Reminder entry pill
        self._write_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._write_bar.get_style_context().add_class("pq-cal-write")
        add_icon = Gtk.Image.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
        add_icon.set_pixel_size(12)
        add_icon.get_style_context().add_class("pq-cal-bell-icon")
        self._entry = Gtk.Entry()
        self._entry.set_has_frame(False)
        self._entry.set_hexpand(True)
        self._entry.set_placeholder_text("Add a reminder, e.g. 15:30")
        self._entry.get_style_context().add_class("pq-cal-entry")
        self._entry.connect("activate", self._on_entry_activate)
        self._entry.connect("changed", self._on_entry_changed)
        self._entry.connect("focus-in-event", self._on_entry_focus_in)
        self._entry.connect("focus-out-event", self._on_entry_focus_out)
        self._entry.connect("key-press-event", self._on_entry_key_press)
        self._write_bar.pack_start(add_icon, False, False, 0)
        self._write_bar.pack_start(self._entry, True, True, 0)

        left.pack_start(day_head, False, False, 0)
        left.pack_start(body_holder, True, True, 0)
        left.pack_start(self._hint_lbl, False, False, 0)
        left.pack_start(self._write_bar, False, False, 0)

        # Right column: month header + weekday names + 6x7 day grid (wrapped for wheel scroll)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        right.set_hexpand(True)

        month_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._month_title_lbl = Gtk.Label()
        self._month_title_lbl.get_style_context().add_class("pq-cal-month-title")
        self._month_title_lbl.set_xalign(0.0)
        self._month_title_lbl.set_margin_start(4)
        self._month_title_lbl.set_hexpand(True)

        self._today_btn = Gtk.Button(label="Today")
        self._today_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._today_btn.set_focus_on_click(False)
        self._today_btn.get_style_context().add_class("pq-cal-today-btn")
        self._today_btn.set_no_show_all(True)
        self._today_btn.connect("clicked", self._on_today_clicked)

        prev_btn = Gtk.Button()
        prev_btn.set_relief(Gtk.ReliefStyle.NONE)
        prev_btn.set_focus_on_click(False)
        prev_btn.get_style_context().add_class("pq-cal-nav-btn")
        prev_btn.set_image(
            Gtk.Image.new_from_icon_name("go-previous-symbolic", Gtk.IconSize.MENU)
        )
        prev_btn.connect("clicked", self._on_move_month, -1)

        next_btn = Gtk.Button()
        next_btn.set_relief(Gtk.ReliefStyle.NONE)
        next_btn.set_focus_on_click(False)
        next_btn.get_style_context().add_class("pq-cal-nav-btn")
        next_btn.set_image(
            Gtk.Image.new_from_icon_name("go-next-symbolic", Gtk.IconSize.MENU)
        )
        next_btn.connect("clicked", self._on_move_month, 1)

        month_head.pack_start(self._month_title_lbl, True, True, 0)
        month_head.pack_end(next_btn, False, False, 0)
        month_head.pack_end(prev_btn, False, False, 0)
        month_head.pack_end(self._today_btn, False, False, 2)

        self._dow_grid = Gtk.Grid()
        self._dow_grid.set_column_homogeneous(True)
        self._dow_grid.set_column_spacing(2)

        self._month_grid = Gtk.Grid()
        self._month_grid.set_column_homogeneous(True)
        self._month_grid.set_row_homogeneous(True)
        self._month_grid.set_column_spacing(2)
        self._month_grid.set_row_spacing(2)
        self._month_grid.set_vexpand(True)

        right.pack_start(month_head, False, False, 0)
        right.pack_start(self._dow_grid, False, False, 0)
        right.pack_start(self._month_grid, True, True, 0)

        month_scroll_box = Gtk.EventBox()
        month_scroll_box.set_visible_window(False)
        month_scroll_box.add_events(Gdk.EventMask.SCROLL_MASK)
        month_scroll_box.connect("scroll-event", self._on_month_scroll)
        month_scroll_box.add(right)

        root.pack_start(left, False, False, 0)
        root.pack_start(month_scroll_box, True, True, 0)

        self._apply_css()
        root.show_all()
        return root

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._week_start = detect_week_start()
        self._wheel_accum = 0.0
        self._theme_sig = None
        self._grid_sig = None
        self._list_sig = None
        self._apply_css()
        self._go_to(date.today())
        self._reminders.see()
        self._refresh_ui()
        self._arm_clock_timer()

    def on_close(self) -> None:
        super().on_close()
        self._stop_clock_timer()
        self._release_entry_focus()
        self._reminders.see()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._grid_sig = None
            self._list_sig = None
            self._apply_css()
            if self._is_open:
                self._refresh_ui()
        elif event_name in ("reminders_changed", "calendars_changed"):
            self._grid_sig = None
            self._list_sig = None
            self._arm_due_timer()
            if self._is_open:
                self._refresh_ui()

    def holds_open(self) -> bool:
        return self._entry_focused or (
            self._widget is not None and self._entry.has_focus()
        )

    def strip_indicator(self) -> Optional[StripIndicator]:
        unseen = self._reminders.unseen_count()
        if unseen <= 0:
            return None
        return StripIndicator(
            icon_name="alarm-symbolic",
            badge=str(unseen),
            color=MISSED_COLOUR,
        )

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_due_timer()
        self._stop_clock_timer()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Background reminder wakeup (no polling while none are pending) ---

    def _stop_due_timer(self) -> None:
        if self._due_timer is not None:
            GLib.source_remove(self._due_timer)
            self._due_timer = None

    def _arm_due_timer(self) -> None:
        self._stop_due_timer()
        if self._stopped:
            return
        nxt = self._reminders.earliest_unsaid()
        if nxt is None:
            return
        now_dt = datetime.now()
        now_min = _minutes_from_datetime(now_dt)
        if nxt.at <= now_min:
            wait_s = 1
        else:
            delta_min = nxt.at - now_min
            wait_s = max(1, min(_MAX_TIMER_SLEEP_S, delta_min * 60 - now_dt.second))
        self._due_timer = GLib.timeout_add_seconds(wait_s, self._on_due_timer)

    def _on_due_timer(self) -> bool:
        self._due_timer = None
        if self._stopped:
            return False
        now_min = now_local_minutes()
        due = self._reminders.take_due(now_min)
        if due:
            push = getattr(self.app, "push_popup", None)
            if callable(push):
                for rem in due:
                    push(PopupKind.reminder(rem.what, when_text(rem.at, now_min)))
            display = Gdk.Display.get_default()
            if display is not None:
                try:
                    display.beep()
                except Exception:  # noqa: BLE001
                    pass
            self._grid_sig = None
            self._list_sig = None
            if self._is_open and self._widget is not None:
                self._refresh_ui()
        self._arm_due_timer()
        return False

    # --- Minute-synced clock timer (only while open) ---

    def _stop_clock_timer(self) -> None:
        if self._clock_timer is not None:
            GLib.source_remove(self._clock_timer)
            self._clock_timer = None

    def _arm_clock_timer(self) -> None:
        self._stop_clock_timer()
        if self._stopped or not self._is_open:
            return
        now_dt = datetime.now()
        wait_s = max(1, 60 - now_dt.second)
        self._clock_timer = GLib.timeout_add_seconds(wait_s, self._on_clock_tick)

    def _on_clock_tick(self) -> bool:
        self._clock_timer = None
        if self._stopped or not self._is_open:
            return False
        today = date.today()
        if today != self._last_today:
            self._last_today = today
            self._grid_sig = None
            self._list_sig = None
        self._refresh_ui()
        self._arm_clock_timer()
        return False

    # --- Navigation & UI updates ---

    def _go_to(self, target: date) -> None:
        self._picked = target
        self._year = target.year
        self._month = target.month
        self._grid_sig = None
        self._list_sig = None

    def _release_entry_focus(self) -> None:
        self._entry_focused = False
        if self._widget is None:
            return
        self._write_bar.get_style_context().remove_class("pq-cal-write-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._entry.has_focus():
            toplevel.set_focus(None)
        self._update_hint()

    def _update_hint(self) -> None:
        if self._widget is None:
            return
        raw = self._entry.get_text()
        if not self._entry_focused or not raw.strip():
            self._hint_lbl.hide()
            return
        now_min = now_local_minutes()
        parsed, why = parse_reminder(raw, self._picked, now_min)
        ctx = self._hint_lbl.get_style_context()
        if parsed is not None:
            _what, at_min = parsed
            ctx.remove_class("pq-cal-hint-dim")
            ctx.add_class("pq-cal-hint-ok")
            self._hint_lbl.set_text(f"{when_text(at_min, now_min)}  ·  Enter")
        elif why is Why.PAST:
            ctx.remove_class("pq-cal-hint-ok")
            ctx.add_class("pq-cal-hint-dim")
            self._hint_lbl.set_text("That time is over")
        else:
            ctx.remove_class("pq-cal-hint-ok")
            ctx.add_class("pq-cal-hint-dim")
            self._hint_lbl.set_text("Add a time, like 6pm or tomorrow")
        self._hint_lbl.show()

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        today = date.today()
        now_dt = datetime.now()
        now_min = _minutes_from_datetime(now_dt)

        # Day header
        self._day_num_lbl.set_text(str(self._picked.day))
        self._weekday_lbl.set_text(self._picked.strftime("%A"))
        iso_week = self._picked.isocalendar()[1]
        self._meta_lbl.set_text(f"{distance_text(self._picked, today)}  ·  W{iso_week}")
        self._clock_lbl.set_text(now_dt.strftime("%H:%M"))

        # Month header + Today chip
        month_first = date(self._year, self._month, 1)
        self._month_title_lbl.set_text(f"{month_first.strftime('%B')} {self._year}")
        away_from_today = (
            (self._year, self._month) != (today.year, today.month)
            or self._picked != today
        )
        self._today_btn.set_visible(away_from_today)

        self._update_hint()
        self._refresh_day_list(now_min)
        self._refresh_month_grid(today)

    def _refresh_day_list(self, now_min: int) -> None:
        day_rems = self._reminders.on_day(self._picked)
        day_events = self._events_on(self._picked)
        nxt = self._reminders.next_upcoming(now_min) if (not day_rems and not day_events) else None

        sig = (
            self._picked,
            tuple((r.at, r.what, r.said) for r in day_rems),
            tuple((e.start, e.end, e.all_day, e.title, e.colour) for e in day_events),
            (nxt.at, nxt.what) if nxt is not None else None,
        )
        if sig == self._list_sig:
            return
        self._list_sig = sig

        for child in self._rem_list_box.get_children():
            self._rem_list_box.remove(child)

        if not day_rems and not day_events:
            self._rem_scroll.hide()
            if nxt is not None:
                self._next_when_lbl.set_text(f"Next: {when_text(nxt.at, now_min)}")
                self._next_what_lbl.set_text(nxt.what)
                self._next_box.show()
            else:
                self._next_box.hide()
            self._empty_box.show()
            return

        self._empty_box.hide()
        self._rem_scroll.show()

        # Combine events and reminders: all-day events first, then chronological.
        entries: list[tuple[bool, int, str, Any]] = []
        for ev in day_events:
            entries.append((not ev.all_day, ev.start, "event", ev))
        for rem in day_rems:
            entries.append((True, rem.at, "rem", rem))
        entries.sort(key=lambda item: (item[0], item[1]))

        for _not_all_day, _at, kind, payload in entries:
            if kind == "event":
                self._rem_list_box.pack_start(
                    self._build_event_row(payload), False, False, 0
                )
            else:
                self._rem_list_box.pack_start(
                    self._build_reminder_row(payload), False, False, 0
                )

        self._rem_list_box.show_all()

    def _build_event_row(self, event: CalendarEvent) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar = Gtk.Box()
        bar.set_size_request(3, -1)
        provider = Gtk.CssProvider()
        css = f".pq-ev-bar {{ background-color: {event.colour.to_css()}; border-radius: 2px; }}"
        try:
            provider.load_from_data(css.encode("utf-8"))
            bar.get_style_context().add_provider(
                provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2
            )
            bar.get_style_context().add_class("pq-ev-bar")
        except GLib.Error:
            pass

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        when_lbl = Gtk.Label(label=event_time_text(event, self._picked))
        when_lbl.get_style_context().add_class("pq-cal-rem-time")
        when_lbl.set_xalign(0.0)
        title_lbl = Gtk.Label(label=event.title)
        title_lbl.get_style_context().add_class("pq-cal-rem-text")
        title_lbl.set_xalign(0.0)
        title_lbl.set_line_wrap(True)
        title_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        col.pack_start(when_lbl, False, False, 0)
        col.pack_start(title_lbl, False, False, 0)

        row.pack_start(bar, False, False, 1)
        row.pack_start(col, True, True, 0)
        return row

    def _build_reminder_row(self, rem: Reminder) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        icon_name = "object-select-symbolic" if rem.said else "alarm-symbolic"
        icon = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
        icon.set_pixel_size(12)
        icon.set_valign(Gtk.Align.START)
        icon.set_margin_top(2)
        icon.get_style_context().add_class(
            "pq-cal-done-icon" if rem.said else "pq-cal-bell-icon"
        )

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        col.set_hexpand(True)
        time_lbl = Gtk.Label(label=time_of_day(rem.at % DAY_MIN))
        time_lbl.get_style_context().add_class(
            "pq-cal-rem-time-said" if rem.said else "pq-cal-rem-time"
        )
        time_lbl.set_xalign(0.0)
        what_lbl = Gtk.Label(label=rem.what)
        what_lbl.get_style_context().add_class(
            "pq-cal-rem-text-said" if rem.said else "pq-cal-rem-text"
        )
        what_lbl.set_xalign(0.0)
        what_lbl.set_line_wrap(True)
        what_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        col.pack_start(time_lbl, False, False, 0)
        col.pack_start(what_lbl, False, False, 0)

        rm_btn = Gtk.Button()
        rm_btn.set_relief(Gtk.ReliefStyle.NONE)
        rm_btn.set_focus_on_click(False)
        rm_btn.set_valign(Gtk.Align.START)
        rm_btn.get_style_context().add_class("pq-cal-rm-btn")
        rm_btn.set_tooltip_text("Remove reminder")
        rm_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        rm_icon.set_pixel_size(11)
        rm_btn.set_image(rm_icon)
        rm_btn.connect("clicked", self._on_remove_reminder, rem.at, rem.what)

        row.pack_start(icon, False, False, 0)
        row.pack_start(col, True, True, 0)
        row.pack_end(rm_btn, False, False, 0)
        return row

    def _refresh_month_grid(self, today: date) -> None:
        days = month_grid(self._year, self._month, self._week_start)
        theme = self._theme()

        dot_counts: list[tuple[Rgba, ...]] = []
        for d in days:
            colours: list[Rgba] = []
            if any(not r.said for r in self._reminders.on_day(d)):
                colours.append(theme.accent)
            for ev in self._events_on(d):
                if len(colours) >= _MAX_DOTS:
                    break
                colours.append(ev.colour)
            dot_counts.append(tuple(colours[:_MAX_DOTS]))

        sig = (
            self._year,
            self._month,
            self._picked,
            today,
            self._week_start,
            theme.accent,
            tuple(dot_counts),
        )
        if sig == self._grid_sig:
            return
        self._grid_sig = sig

        for child in self._dow_grid.get_children():
            self._dow_grid.remove(child)
        for col_idx, d in enumerate(days[:7]):
            dow_lbl = Gtk.Label(label=d.strftime("%a")[:3])
            dow_lbl.get_style_context().add_class("pq-cal-dow")
            dow_lbl.set_halign(Gtk.Align.CENTER)
            self._dow_grid.attach(dow_lbl, col_idx, 0, 1, 1)

        for child in self._month_grid.get_children():
            self._month_grid.remove(child)

        for idx, d in enumerate(days):
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            ctx = btn.get_style_context()
            ctx.add_class("pq-cal-day")

            is_today = d == today
            is_picked = d == self._picked
            in_month = d.year == self._year and d.month == self._month
            if is_today:
                ctx.add_class("pq-cal-day-today")
            elif is_picked:
                ctx.add_class("pq-cal-day-picked")
            elif not in_month:
                ctx.add_class("pq-cal-day-dim")

            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            cell.set_halign(Gtk.Align.CENTER)
            cell.set_valign(Gtk.Align.CENTER)
            num_lbl = Gtk.Label(label=str(d.day))
            cell.pack_start(num_lbl, False, False, 0)

            dots = dot_counts[idx]
            if dots:
                dot_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
                dot_row.set_halign(Gtk.Align.CENTER)
                ink = on_accent(theme.accent)
                for col in dots:
                    dot_col = ink if is_today else col
                    dot = Gtk.Box()
                    dot.set_size_request(3, 3)
                    dot_prov = Gtk.CssProvider()
                    dot_css = f".pq-cal-dot {{ background-color: {dot_col.to_css()}; border-radius: 2px; }}"
                    try:
                        dot_prov.load_from_data(dot_css.encode("utf-8"))
                        dot.get_style_context().add_provider(
                            dot_prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2
                        )
                    except GLib.Error:
                        pass
                    dot.get_style_context().add_class("pq-cal-dot")
                    dot_row.pack_start(dot, False, False, 0)
                cell.pack_start(dot_row, False, False, 0)

            btn.add(cell)
            btn.connect("clicked", self._on_day_clicked, d)
            self._month_grid.attach(btn, idx % 7, idx // 7, 1, 1)

        self._dow_grid.show_all()
        self._month_grid.show_all()

    # --- Callbacks ---

    def _on_entry_activate(self, _entry: Gtk.Entry) -> None:
        now_min = now_local_minutes()
        parsed, _why = parse_reminder(self._entry.get_text(), self._picked, now_min)
        if parsed is None:
            self._update_hint()
            return
        what, at_min = parsed
        if self._reminders.add(what, at_min):
            self._entry.set_text("")
            target = day_from_number(at_min // DAY_MIN)
            if target is not None:
                self._go_to(target)
            self._arm_due_timer()
            self._refresh_ui()

    def _on_entry_changed(self, _entry: Gtk.Entry) -> None:
        self._update_hint()

    def _on_entry_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = True
        self._write_bar.get_style_context().add_class("pq-cal-write-active")
        self._update_hint()
        return False

    def _on_entry_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = False
        self._write_bar.get_style_context().remove_class("pq-cal-write-active")
        self._update_hint()
        return False

    def _on_entry_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            self._release_entry_focus()
            return True
        return False

    def _on_remove_reminder(self, _button: Gtk.Button, at_min: int, what: str) -> None:
        if self._reminders.remove(at_min, what):
            self._grid_sig = None
            self._list_sig = None
            self._arm_due_timer()
            self._refresh_ui()

    def _on_day_clicked(self, _button: Gtk.Button, target: date) -> None:
        self._go_to(target)
        self._refresh_ui()

    def _on_today_clicked(self, _button: Gtk.Button) -> None:
        self._go_to(date.today())
        self._refresh_ui()

    def _on_move_month(self, _button: Gtk.Button, delta: int) -> None:
        self._year, self._month = move_month(self._year, self._month, delta)
        self._grid_sig = None
        self._refresh_ui()

    def _on_month_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        step = 0
        if event.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            step = 1
        elif event.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            step = -1
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if ok:
                self._wheel_accum += dy
                while self._wheel_accum >= 1.0:
                    step += 1
                    self._wheel_accum -= 1.0
                while self._wheel_accum <= -1.0:
                    step -= 1
                    self._wheel_accum += 1.0
        if step != 0:
            self._year, self._month = move_month(self._year, self._month, step)
            self._grid_sig = None
            self._refresh_ui()
        return True
