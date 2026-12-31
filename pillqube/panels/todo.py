"""Todo panel: quick-add task input with natural date parsing and collapsible done list."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import re
import time
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import DATA_DIR, PanelId
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

TODOS_FILENAME = "todos.json"
MAX_TODOS = 300
DAY_MIN = 1440
END_OF_DAY_MIN = 23 * 60 + 59
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_MIN_DATE_ORD = date.min.toordinal()
_MAX_DATE_ORD = date.max.toordinal()

DANGER = Rgba(0xFF, 0x6B, 0x62, 0xFF)
ON_ACCENT = Rgba(0x10, 0x10, 0x12, 0xFF)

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


def now_local_minutes() -> int:
    """Return current local wall-clock time as minutes since 1970-01-01 00:00."""
    now = datetime.now()
    day_index = now.toordinal() - _EPOCH_ORDINAL
    return day_index * DAY_MIN + now.hour * 60 + now.minute


def _now_unix_ms() -> int:
    return int(time.time() * 1000)


def _date_from_day_index(day_index: int) -> Optional[date]:
    ordinal = _EPOCH_ORDINAL + day_index
    if ordinal < _MIN_DATE_ORD or ordinal > _MAX_DATE_ORD:
        return None
    return date.fromordinal(ordinal)


def _parse_time_tuple(groups: tuple[Optional[str], ...]) -> Optional[tuple[int, int]]:
    """Extract a validated 24-hour ``(hour, minute)`` pair from regex groups."""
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
    if minute < 0 or minute >= 60:
        return None

    if ampm is not None:
        if hour < 1 or hour > 12:
            return None
        tag = ampm.lower()
        if tag == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour < 0 or hour > 23:
        return None
    return (hour, minute)


def _make_due(day_index: int, time_pair: Optional[tuple[int, int]]) -> Optional[int]:
    if _date_from_day_index(day_index) is None:
        return None
    tod = (time_pair[0] * 60 + time_pair[1]) if time_pair is not None else END_OF_DAY_MIN
    return day_index * DAY_MIN + tod


def _clean_task_text(prefix: str) -> str:
    stripped = _RE_TRAILING_PREP.sub("", prefix.strip()).strip(" ,;-–—")
    if not stripped:
        return ""
    if stripped[0].islower() and not (len(stripped) > 1 and stripped[1].isupper()):
        return stripped[0].upper() + stripped[1:]
    return stripped


def _resolve_day_month(
    now_date: date,
    month: int,
    day: int,
    year_str: Optional[str],
) -> Optional[int]:
    try:
        if year_str is not None:
            target = date(int(year_str), month, day)
        else:
            target = date(now_date.year, month, day)
            if target < now_date:
                target = date(now_date.year + 1, month, day)
    except ValueError:
        return None
    return target.toordinal() - _EPOCH_ORDINAL


def _resolve_day_word(now_date: date, phrase: str) -> Optional[int]:
    lower = " ".join(phrase.lower().split())
    base_day = now_date.toordinal() - _EPOCH_ORDINAL
    if lower == "today":
        return base_day
    if lower in ("tomorrow", "tmr", "tmrw"):
        return base_day + 1
    if lower == "next week":
        return base_day + 7

    cur_wd = now_date.weekday()
    if lower.startswith("next "):
        wd_name = lower[5:].strip()
        target_wd = _WEEKDAYS.get(wd_name)
        if target_wd is None:
            return None
        days_ahead = (7 - cur_wd) + target_wd
        return base_day + days_ahead

    if lower.startswith("this "):
        lower = lower[5:].strip()
    target_wd = _WEEKDAYS.get(lower)
    if target_wd is None:
        return None
    days_ahead = (target_wd - cur_wd) % 7
    if days_ahead == 0:
        days_ahead = 7
    return base_day + days_ahead


def parse_task(raw: str, now_min: int) -> Optional[tuple[str, Optional[int]]]:
    """Parse ``raw`` into ``(title, due_minutes_or_none)``; ``None`` if blank."""
    cleaned = " ".join(raw.split())
    if not cleaned:
        return None

    now_day = now_min // DAY_MIN
    now_tod = now_min % DAY_MIN
    now_date = _date_from_day_index(now_day)
    if now_date is None:
        return (cleaned, None)

    match = _RE_RELATIVE.search(cleaned)
    if match is not None:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        title = _clean_task_text(cleaned[: match.start()])
        if title and amount > 0:
            if unit.startswith("min"):
                delta_min = amount
            elif unit.startswith(("hr", "hour")):
                delta_min = amount * 60
            elif unit.startswith("day"):
                delta_min = amount * DAY_MIN
            else:
                delta_min = amount * 7 * DAY_MIN
            target_min = now_min + delta_min
            if _date_from_day_index(target_min // DAY_MIN) is not None:
                return (title, target_min)

    match = _RE_ISO_DATE.search(cleaned)
    if match is not None:
        title = _clean_task_text(cleaned[: match.start()])
        if title:
            try:
                target_date = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                target_date = None
            if target_date is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    due = _make_due(target_date.toordinal() - _EPOCH_ORDINAL, time_pair)
                    if due is not None:
                        return (title, due)

    match = _RE_DAY_MONTH.search(cleaned)
    if match is not None:
        title = _clean_task_text(cleaned[: match.start()])
        if title:
            day_num = int(match.group(1))
            month_num = _MONTHS[match.group(2).lower()]
            day_idx = _resolve_day_month(now_date, month_num, day_num, match.group(3))
            if day_idx is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    due = _make_due(day_idx, time_pair)
                    if due is not None:
                        return (title, due)

    match = _RE_MONTH_DAY.search(cleaned)
    if match is not None:
        title = _clean_task_text(cleaned[: match.start()])
        if title:
            month_num = _MONTHS[match.group(1).lower()]
            day_num = int(match.group(2))
            day_idx = _resolve_day_month(now_date, month_num, day_num, match.group(3))
            if day_idx is not None:
                time_groups = match.groups()[3:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    due = _make_due(day_idx, time_pair)
                    if due is not None:
                        return (title, due)

    match = _RE_DAY_WORD.search(cleaned)
    if match is not None:
        title = _clean_task_text(cleaned[: match.start()])
        if title:
            day_idx = _resolve_day_word(now_date, match.group(1))
            if day_idx is not None:
                time_groups = match.groups()[1:]
                has_time = any(g is not None for g in time_groups)
                time_pair = _parse_time_tuple(time_groups) if has_time else None
                if not has_time or time_pair is not None:
                    due = _make_due(day_idx, time_pair)
                    if due is not None:
                        return (title, due)

    match = _RE_TIME_ONLY.search(cleaned)
    if match is not None:
        title = _clean_task_text(cleaned[: match.start()])
        if title:
            time_pair = _parse_time_tuple(match.groups())
            if time_pair is not None:
                target_tod = time_pair[0] * 60 + time_pair[1]
                target_day = now_day if target_tod > now_tod else now_day + 1
                due = _make_due(target_day, time_pair)
                if due is not None:
                    return (title, due)

    return (cleaned, None)


def when_text(due_min: int, now_min: int) -> str:
    """Format a due timestamp relative to ``now_min``."""
    due_day = due_min // DAY_MIN
    due_tod = due_min % DAY_MIN
    now_day = now_min // DAY_MIN
    due_date = _date_from_day_index(due_day)
    now_date = _date_from_day_index(now_day)
    if due_date is None or now_date is None:
        return ""

    diff = due_day - now_day
    if diff == 0:
        day_label = "Today"
    elif diff == 1:
        day_label = "Tomorrow"
    elif diff == -1:
        day_label = "Yesterday"
    elif 2 <= diff <= 6:
        day_label = due_date.strftime("%A")
    elif due_date.year == now_date.year:
        day_label = f"{due_date.day} {due_date.strftime('%b')}"
    else:
        day_label = f"{due_date.day} {due_date.strftime('%b')} {due_date.year}"

    if due_tod == END_OF_DAY_MIN:
        return day_label
    hour, minute = divmod(due_tod, 60)
    return f"{day_label} {hour:02d}:{minute:02d}"


@dataclass
class Todo:
    """Single task entry stored in ``todos.json``."""

    text: str
    due: Optional[int] = None
    done: bool = False
    added_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "due": self.due,
            "done": bool(self.done),
            "added_ms": int(self.added_ms),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Todo]:
        if not isinstance(raw, dict):
            return None
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        due_raw = raw.get("due")
        if due_raw is None:
            due: Optional[int] = None
        elif isinstance(due_raw, int) and not isinstance(due_raw, bool):
            due = due_raw
        else:
            due = None
        done = raw.get("done")
        is_done = bool(done) if isinstance(done, bool) else False
        added_raw = raw.get("added_ms", 0)
        added_ms = (
            max(0, added_raw)
            if isinstance(added_raw, int) and not isinstance(added_raw, bool)
            else 0
        )
        return cls(text=text.strip(), due=due, done=is_done, added_ms=added_ms)


def ordered(items: list[Todo]) -> list[Todo]:
    """Sort open tasks with due dates first, undated open next, and done tasks last."""

    def _sort_key(item: Todo) -> tuple[int, int, int, int]:
        if item.done:
            return (1, 0, -int(item.added_ms), 0)
        if item.due is not None:
            return (0, 0, int(item.due), -int(item.added_ms))
        return (0, 1, -int(item.added_ms), 0)

    return sorted(items, key=_sort_key)[:MAX_TODOS]


def overdue(item: Todo, now_min: int) -> bool:
    """Return True if an open task has passed its due minute."""
    return (not item.done) and (item.due is not None) and (item.due < now_min)


def _parse_todos_list(raw: Any) -> list[Todo]:
    if not isinstance(raw, list):
        return []
    parsed: list[Todo] = []
    for entry in raw:
        item = Todo.from_dict(entry)
        if item is not None:
            parsed.append(item)
    return ordered(parsed)


class TodoPanel(BasePanel):
    """GTK 3 Todo tab with lazy loading, quick-add date preview, and done folding."""

    panel_id = PanelId.TODO

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._items: list[Todo] = []
        self._file: Optional[Path] = None
        self._show_done: bool = False
        self._entry_focused: bool = False
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._list_sig: Optional[tuple[Any, ...]] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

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

        write_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x17)
        write_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        row_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        box_border = Rgba(theme.text.r, theme.text.g, theme.text.b, 0xA6)
        pill_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        pill_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)

        css = f"""
        .pq-todo-write {{
            background-color: {write_bg.to_css()};
            border-radius: 16px;
            padding: 2px 12px 2px 10px;
            min-height: 32px;
        }}
        .pq-todo-write-active {{
            background-color: {write_active.to_css()};
        }}
        .pq-todo-add-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-todo-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 12.5px;
            padding: 0;
            min-height: 24px;
        }}
        .pq-todo-when {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-todo-due-late {{
            color: {DANGER.to_css()};
            font-size: 11.5px;
        }}
        .pq-todo-empty {{
            color: {theme.subtext.to_css()};
            font-size: 12.5px;
        }}
        .pq-todo-row {{
            border-radius: 8px;
            padding: 1px 2px;
            min-height: 28px;
        }}
        .pq-todo-row:hover {{
            background-color: {row_hover.to_css()};
        }}
        .pq-todo-check {{
            background-image: none;
            background-color: transparent;
            border: 1.5px solid {box_border.to_css()};
            border-radius: 5px;
            min-width: 16px;
            min-height: 16px;
            padding: 0;
            margin: 0 2px;
        }}
        .pq-todo-check-done {{
            background-color: {theme.accent.to_css()};
            border: 1.5px solid {theme.accent.to_css()};
            color: {ON_ACCENT.to_css()};
        }}
        .pq-todo-text-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            padding: 2px 4px;
            font-size: 13px;
            min-height: 24px;
        }}
        .pq-todo-text-done {{
            color: {theme.subtext.to_css()};
        }}
        .pq-todo-remove {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 24px;
            min-height: 24px;
            padding: 0;
        }}
        .pq-todo-remove:hover {{
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-todo-done-toggle {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            padding: 2px 6px;
            font-size: 12px;
            font-weight: 600;
            min-height: 26px;
        }}
        .pq-todo-done-toggle:hover {{
            background-color: {row_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-todo-clear {{
            background-image: none;
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 11px;
            padding: 2px 12px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 22px;
        }}
        .pq-todo-clear:hover {{
            background-color: {pill_hover.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("todo CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        # Quick-add bar
        self._write_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._write_bar.get_style_context().add_class("pq-todo-write")

        add_icon = Gtk.Image.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
        add_icon.set_pixel_size(14)
        add_icon.get_style_context().add_class("pq-todo-add-icon")

        self._entry = Gtk.Entry()
        self._entry.set_has_frame(False)
        self._entry.set_hexpand(True)
        self._entry.set_placeholder_text("Add a task, e.g. Pay rent friday")
        self._entry.get_style_context().add_class("pq-todo-entry")
        self._entry.connect("activate", self._on_entry_activate)
        self._entry.connect("changed", self._on_entry_changed)
        self._entry.connect("focus-in-event", self._on_entry_focus_in)
        self._entry.connect("focus-out-event", self._on_entry_focus_out)
        self._entry.connect("key-press-event", self._on_entry_key_press)

        self._when_lbl = Gtk.Label()
        self._when_lbl.get_style_context().add_class("pq-todo-when")
        self._when_lbl.set_no_show_all(True)

        self._write_bar.pack_start(add_icon, False, False, 0)
        self._write_bar.pack_start(self._entry, True, True, 0)
        self._write_bar.pack_end(self._when_lbl, False, False, 0)

        # Empty label
        self._empty_lbl = Gtk.Label(label="Nothing to do")
        self._empty_lbl.get_style_context().add_class("pq-todo-empty")
        self._empty_lbl.set_halign(Gtk.Align.CENTER)
        self._empty_lbl.set_valign(Gtk.Align.START)
        self._empty_lbl.set_margin_top(6)
