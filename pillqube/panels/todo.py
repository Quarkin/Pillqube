"""Todo panel: quick-add task input with natural date parsing and collapsible done list."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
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
_SAVE_POLL_MS = 250

DANGER = Rgba(0xFF, 0x6B, 0x62, 0xFF)
ON_ACCENT = Rgba(0x10, 0x10, 0x12, 0xFF)
ON_ACCENT_LIGHT = Rgba(0xFF, 0xFF, 0xFF, 0xFF)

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
_WEEKDAY_ALT = "|".join(sorted(_WEEKDAYS.keys(), key=len, reverse=True))
_MONTH_ALT = "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))

_RE_RELATIVE = re.compile(
    r"\bin\s+(\d+)\s+(min(?:ute)?s?|hrs?|hours?|days?|weeks?)$",
    re.IGNORECASE,
)
_RE_ISO_DATE = re.compile(
    rf"\b(\d{{4}})-(\d{{2}})-(\d{{2}}){_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_ALT})(?:\s+(\d{{4}}))?{_TIME_SUFFIX}$",
    re.IGNORECASE,
)
_RE_MONTH_DAY = re.compile(
    rf"\b({_MONTH_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+(\d{{4}}))?{_TIME_SUFFIX}$",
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


def _contrast_ink(colour: Rgba) -> Rgba:
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return ON_ACCENT if lum > 140.0 else ON_ACCENT_LIGHT


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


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
        self._loaded: bool = False
        self._store_locked: bool = False
        self._show_done: bool = False
        self._entry_focused: bool = False
        self._stopped: bool = False

        self._dirty: bool = False
        self._edit_gen: int = 0
        self._pending_gen: int = 0
        self._save_in_flight: bool = False
        self._status_msg: Optional[str] = None
        self._status_is_error: bool = False
        self._saver = kept.Saver()

        self._save_timer: Optional[int] = None
        self._minute_timer: Optional[int] = None
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._list_sig: Optional[tuple[Any, ...]] = None

        self._strike_attrs = Pango.AttrList()
        self._strike_attrs.insert(Pango.attr_strikethrough_new(True))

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

        accent_ink = _contrast_ink(theme.accent)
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
        .pq-todo-status {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-todo-status-err {{
            color: {DANGER.to_css()};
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
            color: {accent_ink.to_css()};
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

        # Optional inline status / error notice
        self._status_lbl = Gtk.Label()
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_margin_start(8)
        self._status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._status_lbl.get_style_context().add_class("pq-todo-status")
        self._status_lbl.set_no_show_all(True)

        # Empty label
        self._empty_lbl = Gtk.Label(label="Nothing to do")
        self._empty_lbl.get_style_context().add_class("pq-todo-empty")
        self._empty_lbl.set_halign(Gtk.Align.CENTER)
        self._empty_lbl.set_valign(Gtk.Align.START)
        self._empty_lbl.set_margin_top(6)
        self._empty_lbl.set_no_show_all(True)

        # Scrollable list holder: open tasks + collapsible done header/list
        list_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        self._open_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._open_box.set_no_show_all(True)

        self._done_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._done_bar.set_margin_top(6)
        self._done_bar.set_no_show_all(True)

        self._done_toggle_btn = Gtk.Button()
        self._done_toggle_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._done_toggle_btn.set_focus_on_click(False)
        self._done_toggle_btn.get_style_context().add_class("pq-todo-done-toggle")
        toggle_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._done_chevron = Gtk.Image.new_from_icon_name(
            "pan-end-symbolic", Gtk.IconSize.MENU
        )
        self._done_chevron.set_pixel_size(12)
        self._done_toggle_lbl = Gtk.Label(label="0 done")
        toggle_inner.pack_start(self._done_chevron, False, False, 0)
        toggle_inner.pack_start(self._done_toggle_lbl, False, False, 0)
        self._done_toggle_btn.add(toggle_inner)
        self._done_toggle_btn.connect("clicked", self._on_toggle_done_section)
        self._done_toggle_btn.show_all()

        self._clear_done_btn = Gtk.Button(label="Clear done")
        self._clear_done_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._clear_done_btn.set_focus_on_click(False)
        self._clear_done_btn.get_style_context().add_class("pq-todo-clear")
        self._clear_done_btn.connect("clicked", self._on_clear_done)
        self._clear_done_btn.show()

        self._done_bar.pack_start(self._done_toggle_btn, False, False, 0)
        self._done_bar.pack_end(self._clear_done_btn, False, False, 0)

        self._done_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._done_box.set_no_show_all(True)

        list_holder.pack_start(self._open_box, False, False, 0)
        list_holder.pack_start(self._done_bar, False, False, 0)
        list_holder.pack_start(self._done_box, False, False, 0)
        list_holder.show()

        self._list_scroll = Gtk.ScrolledWindow()
        self._list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_scroll.set_overlay_scrolling(True)
        self._list_scroll.set_vexpand(True)
        self._list_scroll.add(list_holder)
        self._list_scroll.set_no_show_all(True)

        body_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        body_holder.set_vexpand(True)
        body_holder.pack_start(self._empty_lbl, False, False, 0)
        body_holder.pack_start(self._list_scroll, True, True, 0)

        root.pack_start(self._write_bar, False, False, 0)
        root.pack_start(self._status_lbl, False, False, 0)
        root.pack_start(body_holder, True, True, 0)

        self._apply_css()
        root.show_all()
        self._refresh_ui()
        return root

    # --- Persistence helpers ---

    def _todos_path(self) -> Path:
        return self._file if self._file is not None else (DATA_DIR / TODOS_FILENAME)

    def _load_todos(self) -> None:
        path = self._todos_path()
        try:
            raw = kept.try_load(path, list, expected_type=list)
        except kept.SealedFileError as exc:
            logger.warning("todos.json is sealed and locked: %s", exc)
            self._store_locked = True
            self._loaded = False
            self._items = []
            self._status_msg = "Tasks are locked — unlock your keyring and reopen this tab"
            self._status_is_error = True
            return
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(path)
                except OSError:
                    pass
            self._store_locked = False
            self._loaded = True
            self._items = []
            self._status_msg = None
            self._status_is_error = False
            return

        self._store_locked = False
        self._loaded = True
        self._items = _parse_todos_list(raw)
        self._status_msg = None
        self._status_is_error = False

    def _check_saver_done(self) -> None:
        if not self._save_in_flight or self._saver.busy():
            return
        err = self._saver.result()
        self._save_in_flight = False
        if err is not None:
            self._dirty = True
            if kept.is_sealed_error(err):
                self._status_msg = "Keyring locked — changes not saved yet"
            else:
                logger.debug("todo background save failed: %s", err)
                self._status_msg = "Couldn't save tasks"
            self._status_is_error = True
            return

        if self._edit_gen == self._pending_gen:
            self._dirty = False
            if self._status_is_error and self._status_msg in (
                "Keyring locked — changes not saved yet",
                "Couldn't save tasks",
            ):
                self._status_msg = None
                self._status_is_error = False

    def _save_todos(self, *, block: bool = False) -> None:
        if self._store_locked:
            return
        self._items = ordered(self._items)
        if block:
            prior_err = self._saver.wait()
            self._save_in_flight = False
            if prior_err is not None:
                logger.debug("prior todo save failed: %s", prior_err)
                self._dirty = True
            elif self._edit_gen == self._pending_gen:
                self._dirty = False
            if not self._dirty:
                return
            path = self._todos_path()
            payload = [item.to_dict() for item in self._items]
            use_seal = kept.has_sealer() or kept.is_sealed_file(path)
            try:
                kept.save(path, payload, seal=use_seal)
                self._dirty = False
                self._status_msg = None
                self._status_is_error = False
            except kept.SealedFileError as exc:
                logger.warning("todo save skipped (keyring locked): %s", exc)
                self._status_msg = "Keyring locked — changes not saved yet"
                self._status_is_error = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("todo save failed: %s", exc)
                self._status_msg = "Couldn't save tasks"
                self._status_is_error = True
            return

        self._edit_gen += 1
        self._dirty = True
        self._flush_save_async()

    def _flush_save_async(self) -> None:
        if self._store_locked:
            return
        self._check_saver_done()
        if not self._dirty:
            self._stop_save_timer()
            return
        if self._saver.busy():
            self._ensure_save_timer()
            return

        path = self._todos_path()
        payload = [item.to_dict() for item in self._items]
        use_seal = kept.has_sealer() or kept.is_sealed_file(path)
        self._pending_gen = self._edit_gen
        self._save_in_flight = True

        def _write_job() -> None:
            kept.save(path, payload, seal=use_seal)

        try:
            self._saver.start(_write_job)
        except Exception as exc:  # noqa: BLE001
            self._save_in_flight = False
            logger.debug("could not start todo save thread: %s", exc)
            self._status_msg = "Couldn't save tasks"
            self._status_is_error = True
            self._sync_status()
            return
        self._ensure_save_timer()

    def _ensure_save_timer(self) -> None:
        if self._save_timer is None and not self._stopped:
            self._save_timer = GLib.timeout_add(_SAVE_POLL_MS, self._on_save_tick)

    def _stop_save_timer(self) -> None:
        if self._save_timer is not None:
            GLib.source_remove(self._save_timer)
            self._save_timer = None

    def _on_save_tick(self) -> bool:
        if self._stopped:
            self._save_timer = None
            return False
        self._check_saver_done()
        if self._dirty and not self._saver.busy() and not self._status_is_error:
            self._flush_save_async()
        self._sync_status()
        if not self._save_in_flight and (not self._dirty or self._status_is_error):
            self._save_timer = None
            return False
        return True

    # --- Minute timer (keeps overdue highlights and relative labels current while open) ---

    def _arm_minute_timer(self) -> None:
        self._stop_minute_timer()
        if self._stopped or not self._is_open:
            return
        now = datetime.now()
        wait_s = max(1, 60 - now.second)
        self._minute_timer = GLib.timeout_add_seconds(wait_s, self._on_minute_tick)

    def _stop_minute_timer(self) -> None:
        if self._minute_timer is not None:
            GLib.source_remove(self._minute_timer)
            self._minute_timer = None

    def _on_minute_tick(self) -> bool:
        self._minute_timer = None
        if self._stopped or not self._is_open:
            return False
        if self._widget is not None:
            self._update_when_hint()
            self._refresh_ui()
        self._arm_minute_timer()
        return False

    # --- Panel lifecycle ---

    def holds_open(self) -> bool:
        return self._entry_focused or (
            self._widget is not None and self._entry.has_focus()
        )

    def on_open(self) -> None:
        super().on_open()
        self._theme_sig = None
        self._apply_css()
        if not self._loaded or self._store_locked:
            self._load_todos()
        self._list_sig = None
        self._update_when_hint()
        self._refresh_ui()
        self._arm_minute_timer()

    def on_close(self) -> None:
        super().on_close()
        self._stop_minute_timer()
        self._release_entry_focus()
        if self._dirty and not self._store_locked and not self._saver.busy():
            self._flush_save_async()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._apply_css()
            if self._is_open and self._widget is not None:
                self._list_sig = None
                self._refresh_ui()
        elif event_name == "todos_changed":
            if not self._dirty and not self._save_in_flight:
                self._load_todos()
                self._list_sig = None
                if self._is_open and self._widget is not None:
                    self._refresh_ui()

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_minute_timer()
        self._stop_save_timer()
        if not self._store_locked:
            self._save_todos(block=True)
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- UI helpers ---

    def _release_entry_focus(self) -> None:
        self._entry_focused = False
        if self._widget is None:
            return
        self._write_bar.get_style_context().remove_class("pq-todo-write-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._entry.has_focus():
            toplevel.set_focus(None)

    def _sync_status(self) -> None:
        if self._widget is None:
            return
        if not self._status_msg:
            self._status_lbl.hide()
            return
        ctx = self._status_lbl.get_style_context()
        if self._status_is_error:
            ctx.add_class("pq-todo-status-err")
        else:
            ctx.remove_class("pq-todo-status-err")
        self._status_lbl.set_text(self._status_msg)
        self._status_lbl.show()

    def _update_when_hint(self) -> None:
        if self._widget is None:
            return
        raw = self._entry.get_text()
        if not raw.strip():
            self._when_lbl.hide()
            return
        now_min = now_local_minutes()
        parsed = parse_task(raw, now_min)
        if parsed is None or parsed[1] is None:
            self._when_lbl.hide()
            return
        due_min = parsed[1]
        hint = when_text(due_min, now_min)
        if not hint:
            self._when_lbl.hide()
            return
        ctx = self._when_lbl.get_style_context()
        if due_min < now_min:
            ctx.remove_class("pq-todo-when")
            ctx.add_class("pq-todo-due-late")
        else:
            ctx.remove_class("pq-todo-due-late")
            ctx.add_class("pq-todo-when")
        self._when_lbl.set_text(hint)
        self._when_lbl.show()

    def _make_row(self, item: Todo, now_min: int) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.get_style_context().add_class("pq-todo-row")

        check_btn = Gtk.Button()
        check_btn.set_relief(Gtk.ReliefStyle.NONE)
        check_btn.set_focus_on_click(False)
        check_btn.set_valign(Gtk.Align.START)
        check_btn.set_margin_top(4)
        c_ctx = check_btn.get_style_context()
        c_ctx.add_class("pq-todo-check")
        if item.done:
            c_ctx.add_class("pq-todo-check-done")
            tick = Gtk.Image.new_from_icon_name("object-select-symbolic", Gtk.IconSize.MENU)
            tick.set_pixel_size(11)
            check_btn.set_image(tick)
            check_btn.set_tooltip_text("Mark not done")
        else:
            check_btn.set_tooltip_text("Mark done")
        check_btn.connect("clicked", self._on_toggle_item, item)

        text_btn = Gtk.Button()
        text_btn.set_relief(Gtk.ReliefStyle.NONE)
        text_btn.set_focus_on_click(False)
        text_btn.set_hexpand(True)
        text_btn.get_style_context().add_class("pq-todo-text-btn")
        text_lbl = Gtk.Label(label=item.text)
        text_lbl.set_xalign(0.0)
        text_lbl.set_line_wrap(True)
        text_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        if item.done:
            text_lbl.set_attributes(self._strike_attrs)
            text_lbl.get_style_context().add_class("pq-todo-text-done")
        text_btn.add(text_lbl)
        text_btn.connect("clicked", self._on_toggle_item, item)

        rm_btn = Gtk.Button()
        rm_btn.set_relief(Gtk.ReliefStyle.NONE)
        rm_btn.set_focus_on_click(False)
        rm_btn.set_valign(Gtk.Align.START)
        rm_btn.set_margin_top(1)
        rm_btn.get_style_context().add_class("pq-todo-remove")
        rm_btn.set_tooltip_text("Remove task")
        rm_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        rm_icon.set_pixel_size(11)
        rm_btn.set_image(rm_icon)
        rm_btn.connect("clicked", self._on_remove_item, item)

        row.pack_start(check_btn, False, False, 0)
        row.pack_start(text_btn, True, True, 0)
        if item.due is not None and not item.done:
            due_str = when_text(item.due, now_min)
            if due_str:
                due_lbl = Gtk.Label(label=due_str)
                due_lbl.set_valign(Gtk.Align.START)
                due_lbl.set_margin_top(5)
                due_lbl.get_style_context().add_class(
                    "pq-todo-due-late" if overdue(item, now_min) else "pq-todo-when"
                )
                row.pack_end(due_lbl, False, False, 2)
        row.pack_end(rm_btn, False, False, 0)
        return row

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        self._entry.set_sensitive(not self._store_locked)
        self._sync_status()

        open_items = [it for it in self._items if not it.done]
        done_items = [it for it in self._items if it.done]
        now_min = now_local_minutes()

        if self._store_locked:
            self._list_sig = None
            _clear_children(self._open_box)
            _clear_children(self._done_box)
            self._list_scroll.hide()
            self._empty_lbl.set_text("Tasks are locked")
            self._empty_lbl.show()
            return

        if not open_items and not done_items:
            self._list_sig = ()
            _clear_children(self._open_box)
            _clear_children(self._done_box)
            self._list_scroll.hide()
            self._empty_lbl.set_text("Nothing to do")
            self._empty_lbl.show()
            return

        self._list_scroll.show()
        if not open_items:
            self._empty_lbl.set_text("All done")
            self._empty_lbl.show()
        else:
            self._empty_lbl.hide()

        sig = (
            self._show_done,
            tuple(
                (
                    id(it),
                    it.text,
                    it.due,
                    it.done,
                    overdue(it, now_min),
                    when_text(it.due, now_min) if (it.due is not None and not it.done) else "",
                )
                for it in self._items
            ),
        )
        if sig == self._list_sig:
            return
        self._list_sig = sig

        _clear_children(self._open_box)
        if open_items:
            for item in open_items:
                self._open_box.pack_start(self._make_row(item, now_min), False, False, 0)
            self._open_box.show_all()
            self._open_box.show()
        else:
            self._open_box.hide()

        _clear_children(self._done_box)
        if done_items:
            self._done_chevron.set_from_icon_name(
                "pan-down-symbolic" if self._show_done else "pan-end-symbolic",
                Gtk.IconSize.MENU,
            )
            self._done_toggle_lbl.set_text(f"{len(done_items)} done")
            self._done_bar.show()
            if self._show_done:
                for item in done_items:
                    self._done_box.pack_start(self._make_row(item, now_min), False, False, 0)
                self._done_box.show_all()
                self._done_box.show()
            else:
                self._done_box.hide()
        else:
            self._done_bar.hide()
            self._done_box.hide()

    # --- Event handlers ---

    def _on_entry_activate(self, _entry: Gtk.Entry) -> None:
        if self._store_locked:
            return
        raw = self._entry.get_text()
        parsed = parse_task(raw, now_local_minutes())
        if parsed is None:
            return
        if len(self._items) >= MAX_TODOS:
            self._status_msg = f"Limit of {MAX_TODOS} tasks reached — clear done tasks first"
            self._status_is_error = True
            self._sync_status()
            return

        title, due_min = parsed
        self._items.append(
            Todo(
                text=title,
                due=due_min,
                done=False,
                added_ms=_now_unix_ms(),
            )
        )
        self._entry.set_text("")
        if self._status_msg and self._status_msg.startswith("Limit of"):
            self._status_msg = None
            self._status_is_error = False
        self._save_todos(block=False)
        self._list_sig = None
        self._update_when_hint()
        self._refresh_ui()

    def _on_entry_changed(self, _entry: Gtk.Entry) -> None:
        self._update_when_hint()

    def _on_entry_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = True
        self._write_bar.get_style_context().add_class("pq-todo-write-active")
        return False

    def _on_entry_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = False
        self._write_bar.get_style_context().remove_class("pq-todo-write-active")
        return False

    def _on_entry_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            if self._entry.get_text():
                self._entry.set_text("")
            else:
                self._release_entry_focus()
            return True
        return False

    def _on_toggle_item(self, _button: Gtk.Button, target: Todo) -> None:
        if self._store_locked:
            return
        for item in self._items:
            if item is target:
                item.done = not item.done
                self._save_todos(block=False)
                self._list_sig = None
                self._refresh_ui()
                return

    def _on_remove_item(self, _button: Gtk.Button, target: Todo) -> None:
        if self._store_locked:
            return
        before = len(self._items)
        self._items = [it for it in self._items if it is not target]
        if len(self._items) != before:
            if self._status_msg and self._status_msg.startswith("Limit of"):
                self._status_msg = None
                self._status_is_error = False
            self._save_todos(block=False)
            self._list_sig = None
            self._refresh_ui()

    def _on_toggle_done_section(self, _button: Gtk.Button) -> None:
        self._show_done = not self._show_done
        self._list_sig = None
        self._refresh_ui()

    def _on_clear_done(self, _button: Gtk.Button) -> None:
        if self._store_locked:
            return
        before = len(self._items)
        self._items = [it for it in self._items if not it.done]
        if len(self._items) != before:
            self._show_done = False
            if self._status_msg and self._status_msg.startswith("Limit of"):
                self._status_msg = None
                self._status_is_error = False
            self._save_todos(block=False)
            self._list_sig = None
            self._refresh_ui()
