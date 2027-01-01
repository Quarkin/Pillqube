"""Pure-Python RFC 5545 (.ics) parser, timezone resolver, and RRULE expander."""

from __future__ import annotations

import calendar as cal_mod
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
import re
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pillqube.core.config import Rgba

DAY_MIN = 1440
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_MIN_DATE_ORD = date.min.toordinal()
_MAX_DATE_ORD = date.max.toordinal()

MAX_OCCURRENCES_PER_EVENT = 500
MAX_RRULE_STEPS = 5000
MAX_EVENTS_PER_FEED = 1000
MAX_EVENTS_PER_DAY = 50

_WEEKDAY_CODES: dict[str, int] = {
    "MO": 0,
    "TU": 1,
    "WE": 2,
    "TH": 3,
    "FR": 4,
    "SA": 5,
    "SU": 6,
}

_BYDAY_RE = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$", re.IGNORECASE)
_DURATION_RE = re.compile(
    r"^([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$",
    re.IGNORECASE,
)
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})(?::?(\d{2}))?$")
_TEXT_OFFSET_RE = re.compile(r"^(?:UTC|GMT)([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_ETC_GMT_RE = re.compile(r"^ETC/GMT([+-])(\d{1,2})$", re.IGNORECASE)

# Common Microsoft/Outlook Windows timezone names mapped to IANA identifiers.
_WINDOWS_TZ_MAP: dict[str, str] = {
    "utc": "UTC",
    "coordinated universal time": "UTC",
    "gmt standard time": "Europe/London",
    "greenwich standard time": "Atlantic/Reykjavik",
    "w. europe standard time": "Europe/Berlin",
    "central europe standard time": "Europe/Budapest",
    "central european standard time": "Europe/Warsaw",
    "romance standard time": "Europe/Paris",
    "e. europe standard time": "Europe/Chisinau",
    "fle standard time": "Europe/Kiev",
    "gtb standard time": "Europe/Bucharest",
    "turkey standard time": "Europe/Istanbul",
    "russian standard time": "Europe/Moscow",
    "arabian standard time": "Asia/Dubai",
    "arab standard time": "Asia/Riyadh",
    "iran standard time": "Asia/Tehran",
    "pakistan standard time": "Asia/Karachi",
    "india standard time": "Asia/Kolkata",
    "sri lanka standard time": "Asia/Colombo",
    "nepal standard time": "Asia/Kathmandu",
    "bangladesh standard time": "Asia/Dhaka",
    "central asia standard time": "Asia/Almaty",
    "se asia standard time": "Asia/Bangkok",
    "singapore standard time": "Asia/Singapore",
    "china standard time": "Asia/Shanghai",
    "taipei standard time": "Asia/Taipei",
    "korea standard time": "Asia/Seoul",
    "tokyo standard time": "Asia/Tokyo",
    "aus central standard time": "Australia/Darwin",
    "aus eastern standard time": "Australia/Sydney",
    "e. australia standard time": "Australia/Brisbane",
    "cen. australia standard time": "Australia/Adelaide",
    "w. australia standard time": "Australia/Perth",
    "tasmania standard time": "Australia/Hobart",
    "new zealand standard time": "Pacific/Auckland",
    "eastern standard time": "America/New_York",
    "us eastern standard time": "America/Indiana/Indianapolis",
    "central standard time": "America/Chicago",
    "canada central standard time": "America/Regina",
    "mountain standard time": "America/Denver",
    "us mountain standard time": "America/Phoenix",
    "pacific standard time": "America/Los_Angeles",
    "alaskan standard time": "America/Anchorage",
    "hawaiian standard time": "Pacific/Honolulu",
    "atlantic standard time": "America/Halifax",
    "newfoundland standard time": "America/St_Johns",
    "e. south america standard time": "America/Sao_Paulo",
    "argentina standard time": "America/Buenos_Aires",
    "sa pacific standard time": "America/Bogota",
    "central standard time (mexico)": "America/Mexico_City",
    "south africa standard time": "Africa/Johannesburg",
    "egypt standard time": "Africa/Cairo",
    "e. africa standard time": "Africa/Nairobi",
    "w. central africa standard time": "Africa/Lagos",
    "israel standard time": "Asia/Jerusalem",
    "south-east asia standard time": "Asia/Bangkok",
}

COMMON_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("", "System local"),
    ("UTC", "UTC"),
    ("Asia/Kolkata", "India (IST · Asia/Kolkata)"),
    ("Europe/London", "London (Europe/London)"),
    ("Europe/Berlin", "Berlin (Europe/Berlin)"),
    ("Europe/Paris", "Paris (Europe/Paris)"),
    ("America/New_York", "New York (America/New_York)"),
    ("America/Chicago", "Chicago (America/Chicago)"),
    ("America/Denver", "Denver (America/Denver)"),
    ("America/Los_Angeles", "Los Angeles (America/Los_Angeles)"),
    ("Asia/Dubai", "Dubai (Asia/Dubai)"),
    ("Asia/Singapore", "Singapore (Asia/Singapore)"),
    ("Asia/Tokyo", "Tokyo (Asia/Tokyo)"),
    ("Australia/Sydney", "Sydney (Australia/Sydney)"),
)


def day_number(d: date) -> int:
    return d.toordinal() - _EPOCH_ORDINAL


def day_from_number(num: int) -> Optional[date]:
    ordinal = _EPOCH_ORDINAL + num
    if ordinal < _MIN_DATE_ORD or ordinal > _MAX_DATE_ORD:
        return None
    return date.fromordinal(ordinal)


def local_tzinfo() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_tz(
    tzid: Optional[str],
    custom_tzmap: Optional[dict[str, tzinfo]] = None,
) -> Optional[tzinfo]:
    """Resolve an IANA name, Windows timezone name, or UTC offset to ``tzinfo``."""
    if not tzid:
        return None
    cleaned = tzid.strip().strip('"').strip("'")
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in ("utc", "gmt", "z", "etc/utc", "etc/gmt"):
        return timezone.utc

    mapped = _WINDOWS_TZ_MAP.get(low)
    if mapped is not None:
        try:
            return ZoneInfo(mapped)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass

    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        pass

    m_etc = _ETC_GMT_RE.match(cleaned)
    if m_etc:
        # POSIX Etc/GMT sign convention is reversed from ISO offsets.
        sign = -1 if m_etc.group(1) == "+" else 1
        hours = int(m_etc.group(2))
        if hours <= 14:
            return timezone(timedelta(hours=sign * hours))

    m_txt = _TEXT_OFFSET_RE.match(cleaned)
    if m_txt:
        sign = 1 if m_txt.group(1) == "+" else -1
        hours = int(m_txt.group(2))
        mins = int(m_txt.group(3) or 0)
        if hours <= 14 and mins < 60:
            return timezone(timedelta(hours=sign * hours, minutes=sign * mins))

    m_off = _OFFSET_RE.match(cleaned)
    if m_off:
        sign = 1 if m_off.group(1) == "+" else -1
        hours = int(m_off.group(2))
        mins = int(m_off.group(3))
        secs = int(m_off.group(4) or 0)
        if hours <= 14 and mins < 60 and secs < 60:
            return timezone(
                timedelta(hours=sign * hours, minutes=sign * mins, seconds=sign * secs)
            )

    if custom_tzmap and cleaned in custom_tzmap:
        return custom_tzmap[cleaned]
    return None


def resolve_display_tz(tz_name: str) -> tzinfo:
    """Return the configured display timezone, falling back to system local time."""
    if tz_name and tz_name.strip():
        resolved = resolve_tz(tz_name)
        if resolved is not None:
            return resolved
    return local_tzinfo()


def is_valid_tz_name(tz_name: str) -> bool:
    """Return True for empty string (system local) or a valid timezone name."""
    cleaned = tz_name.strip()
    if not cleaned:
        return True
    return resolve_tz(cleaned) is not None


def _parse_offset_tz(raw: str) -> Optional[tzinfo]:
    match = _OFFSET_RE.match(raw.strip())
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    hours = int(match.group(2))
    mins = int(match.group(3))
    secs = int(match.group(4) or 0)
    if hours > 14 or mins >= 60 or secs >= 60:
        return None
    return timezone(timedelta(hours=sign * hours, minutes=sign * mins, seconds=sign * secs))


def _unfold_lines(raw_text: str) -> list[str]:
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    unfolded: list[str] = []
    for line in text.split("\n"):
        if line and line[0] in (" ", "\t") and unfolded:
            unfolded[-1] += line[1:]
        elif line:
            unfolded.append(line)
    return unfolded


def _split_unquoted(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == sep and not in_quotes:
            parts.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _parse_prop(line: str) -> Optional[tuple[str, dict[str, str], str]]:
    """Split an unfolded RFC 5545 line into ``(NAME, params, raw_value)``."""
    in_quotes = False
    colon_idx = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon_idx = idx
            break
    if colon_idx <= 0:
        return None

    left = line[:colon_idx]
    value = line[colon_idx + 1 :]
    segments = _split_unquoted(left, ";")
    name = segments[0].strip().upper()
    if not name:
        return None

    params: dict[str, str] = {}
    for seg in segments[1:]:
        if "=" not in seg:
            continue
        p_key, p_val = seg.split("=", 1)
        p_key_up = p_key.strip().upper()
        p_val_clean = p_val.strip()
        if len(p_val_clean) >= 2 and p_val_clean[0] == '"' and p_val_clean[-1] == '"':
            p_val_clean = p_val_clean[1:-1]
        if p_key_up:
            params[p_key_up] = p_val_clean
    return (name, params, value)


def _unescape_text(raw: str) -> str:
    """Single-pass RFC 5545 TEXT unescaping."""
    out: list[str] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch == "\\" and (idx + 1) < length:
            nxt = raw[idx + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in ("\\", ",", ";"):
                out.append(nxt)
            else:
                out.append(nxt)
            idx += 2
        else:
            out.append(ch)
            idx += 1
    return "".join(out)


def _parse_ics_dt(
    raw_value: str,
    params: dict[str, str],
    custom_tzmap: dict[str, tzinfo],
) -> Optional[tuple[datetime | date, bool, Optional[tzinfo]]]:
    """Return ``(value, is_all_day, source_tz)`` or ``None``."""
    val = raw_value.strip()
    if not val:
        return None

    is_date = params.get("VALUE", "").upper() == "DATE" or (
        len(val) == 8 and val.isdigit()
    )
    if is_date:
        digits = val[:8]
        if len(digits) != 8 or not digits.isdigit():
            return None
        try:
            d = date(int(digits[0:4]), int(digits[4:6]), int(digits[6:8]))
            return (d, True, None)
        except ValueError:
            return None

    is_utc = val.endswith("Z") or val.endswith("z")
    core = val[:-1] if is_utc else val
    if "T" not in core and "t" not in core:
        return None
    date_part, time_part = core.replace("t", "T").split("T", 1)
    if len(date_part) != 8 or not date_part.isdigit():
        return None
    if len(time_part) < 4 or not time_part[:4].isdigit():
        return None
    sec_str = time_part[4:6] if len(time_part) >= 6 and time_part[4:6].isdigit() else "00"

    try:
        year = int(date_part[0:4])
        month = int(date_part[4:6])
        day = int(date_part[6:8])
        hour = int(time_part[0:2])
        minute = int(time_part[2:4])
        second = int(sec_str)
    except ValueError:
        return None

    if is_utc:
        src_tz: Optional[tzinfo] = timezone.utc
    else:
        src_tz = resolve_tz(params.get("TZID"), custom_tzmap)

    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=src_tz)
    except ValueError:
        return None
    return (dt, False, src_tz)


def _parse_duration(raw: str) -> Optional[timedelta]:
    match = _DURATION_RE.match(raw.strip())
    if not match:
        return None
    sign, w, d, h, m, s = match.groups()
    if sign == "-":
        return None
    if not any((w, d, h, m, s)):
        return None
    return timedelta(
        weeks=int(w or 0),
        days=int(d or 0),
        hours=int(h or 0),
        minutes=int(m or 0),
        seconds=int(s or 0),
    )


# --- Domain types ---


@dataclass(frozen=True)
class CalendarEvent:
    """Single calendar event occurrence in display timezone minutes since 1970-01-01."""

    title: str
    start: int
    end: int
    all_day: bool = False
    colour: Rgba = Rgba(0x2B, 0xE4, 0xEA, 0xFF)
    feed_name: str = ""
    location: str = ""


@dataclass(frozen=True)
class _RRule:
    freq: str  # DAILY | WEEKLY | MONTHLY | YEARLY
    interval: int = 1
    count: Optional[int] = None
    until_date: Optional[date] = None
    until_utc: Optional[datetime] = None
    by_day: tuple[tuple[Optional[int], int], ...] = ()
    by_monthday: tuple[int, ...] = ()
    by_month: tuple[int, ...] = ()
    wkst: int = 0  # 0=Mon..6=Sun


@dataclass
class _RawEvent:
    uid: str = ""
    summary: str = ""
    location: str = ""
    cancelled: bool = False
    all_day: bool = False
    start: Optional[datetime | date] = None
    src_tz: Optional[tzinfo] = None
    end: Optional[datetime | date] = None
    duration: Optional[timedelta] = None
    rrule: Optional[_RRule] = None
    exdates_date: set[date] = field(default_factory=set)
    exdates_utc_min: set[int] = field(default_factory=set)
    recurrence_id_date: Optional[date] = None
    recurrence_id_utc_min: Optional[int] = None


@dataclass
class IcsCalendar:
    """Parsed `.ics` calendar holding raw VEVENT templates ready for range expansion."""

    name: str
    events: list[_RawEvent]
    custom_tzmap: dict[str, tzinfo]


def _to_utc_minute(val: datetime | date, src_tz: Optional[tzinfo]) -> int:
    if isinstance(val, datetime):
        aware = val if val.tzinfo is not None else val.replace(tzinfo=src_tz or local_tzinfo())
        utc = aware.astimezone(timezone.utc)
        return day_number(utc.date()) * DAY_MIN + utc.hour * 60 + utc.minute
    return day_number(val) * DAY_MIN


def _parse_rrule(raw: str, custom_tzmap: dict[str, tzinfo]) -> Optional[_RRule]:
    pairs: dict[str, str] = {}
    for item in raw.split(";"):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        pairs[k.strip().upper()] = v.strip()

    freq = pairs.get("FREQ", "").upper()
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return None

    interval = 1
    raw_int = pairs.get("INTERVAL", "")
    if raw_int.isdigit():
        interval = max(1, min(1000, int(raw_int)))

    count: Optional[int] = None
    raw_cnt = pairs.get("COUNT", "")
    if raw_cnt.isdigit():
        count = max(1, min(MAX_RRULE_STEPS, int(raw_cnt)))

    until_date: Optional[date] = None
    until_utc: Optional[datetime] = None
    if "UNTIL" in pairs:
        parsed_u = _parse_ics_dt(pairs["UNTIL"], {}, custom_tzmap)
        if parsed_u is not None:
            u_val, u_all_day, u_tz = parsed_u
            if u_all_day and isinstance(u_val, date) and not isinstance(u_val, datetime):
                until_date = u_val
            elif isinstance(u_val, datetime):
                aware = u_val if u_val.tzinfo is not None else u_val.replace(
                    tzinfo=u_tz or timezone.utc
                )
                until_utc = aware.astimezone(timezone.utc)

    by_day: list[tuple[Optional[int], int]] = []
    if "BYDAY" in pairs:
        for tok in pairs["BYDAY"].split(","):
            m = _BYDAY_RE.match(tok.strip())
            if m:
                ord_val = int(m.group(1)) if m.group(1) else None
                wd = _WEEKDAY_CODES[m.group(2).upper()]
                if ord_val is None or (-53 <= ord_val <= 53 and ord_val != 0):
                    by_day.append((ord_val, wd))

    by_monthday: list[int] = []
    if "BYMONTHDAY" in pairs:
        for tok in pairs["BYMONTHDAY"].split(","):
            s = tok.strip()
            if re.fullmatch(r"[+-]?\d{1,2}", s):
                n = int(s)
                if -31 <= n <= 31 and n != 0:
                    by_monthday.append(n)

    by_month: list[int] = []
    if "BYMONTH" in pairs:
        for tok in pairs["BYMONTH"].split(","):
            s = tok.strip()
            if s.isdigit():
                n = int(s)
                if 1 <= n <= 12:
                    by_month.append(n)

    wkst = _WEEKDAY_CODES.get(pairs.get("WKST", "MO").upper(), 0)
    return _RRule(
        freq=freq,
        interval=interval,
        count=count,
        until_date=until_date,
        until_utc=until_utc,
        by_day=tuple(by_day),
        by_monthday=tuple(by_monthday),
        by_month=tuple(by_month),
        wkst=wkst,
    )


def parse_ics(raw_text: str, fallback_name: str = "") -> Optional[IcsCalendar]:
    """Parse an RFC 5545 `.ics` document; return ``None`` if it isn't a VCALENDAR."""
    lines = _unfold_lines(raw_text)
    if not any(line.strip().upper() == "BEGIN:VCALENDAR" for line in lines[:12]):
        return None

    cal_name = fallback_name
    custom_tzmap: dict[str, tzinfo] = {}
    events: list[_RawEvent] = []

    in_vtimezone = False
    in_tz_sub = False
    cur_tzid = ""
    cur_tz_offset: Optional[tzinfo] = None
    cur_tz_sub_kind = ""

    cur_event: Optional[_RawEvent] = None
    sub_depth = 0  # Ignore nested VALARM blocks inside VEVENT

    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VTIMEZONE":
            in_vtimezone = True
            cur_tzid = ""
            cur_tz_offset = None
            continue
        if upper == "END:VTIMEZONE":
            if in_vtimezone and cur_tzid and cur_tz_offset is not None:
                custom_tzmap[cur_tzid] = cur_tz_offset
            in_vtimezone = False
            in_tz_sub = False
            continue
        if in_vtimezone:
            if upper in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
                in_tz_sub = True
                cur_tz_sub_kind = upper[6:]
                continue
            if upper in ("END:STANDARD", "END:DAYLIGHT"):
                in_tz_sub = False
                continue
            prop = _parse_prop(line)
            if prop is None:
                continue
            p_name, _p_params, p_val = prop
            if not in_tz_sub and p_name == "TZID":
                cur_tzid = p_val.strip()
            elif in_tz_sub and p_name == "TZOFFSETTO":
                parsed_off = _parse_offset_tz(p_val)
                if parsed_off is not None and (
                    cur_tz_offset is None or cur_tz_sub_kind == "STANDARD"
                ):
                    cur_tz_offset = parsed_off
            continue

        if upper == "BEGIN:VEVENT":
            cur_event = _RawEvent()
            sub_depth = 0
            continue
        if upper == "END:VEVENT":
            if cur_event is not None and cur_event.start is not None:
                events.append(cur_event)
            cur_event = None
            sub_depth = 0
            continue

        if cur_event is not None:
            if upper.startswith("BEGIN:"):
                sub_depth += 1
                continue
            if upper.startswith("END:"):
                if sub_depth > 0:
                    sub_depth -= 1
                continue
            if sub_depth > 0:
                continue

        prop = _parse_prop(line)
        if prop is None:
            continue
        p_name, p_params, p_val = prop

        if cur_event is None:
            if p_name == "X-WR-CALNAME" and not cal_name:
                cal_name = _unescape_text(p_val).strip()
            continue

        if p_name == "UID":
            cur_event.uid = p_val.strip()
        elif p_name == "SUMMARY":
            cur_event.summary = _unescape_text(p_val).strip()
        elif p_name == "LOCATION":
            cur_event.location = _unescape_text(p_val).strip()
        elif p_name == "STATUS":
            if p_val.strip().upper() == "CANCELLED":
                cur_event.cancelled = True
        elif p_name == "DTSTART":
            parsed = _parse_ics_dt(p_val, p_params, custom_tzmap)
            if parsed is not None:
                cur_event.start, cur_event.all_day, cur_event.src_tz = parsed
        elif p_name == "DTEND":
            parsed = _parse_ics_dt(p_val, p_params, custom_tzmap)
            if parsed is not None:
                cur_event.end = parsed[0]
        elif p_name == "DURATION":
            cur_event.duration = _parse_duration(p_val)
        elif p_name == "RRULE":
            cur_event.rrule = _parse_rrule(p_val, custom_tzmap)
        elif p_name == "EXDATE":
            for part in p_val.split(","):
                parsed = _parse_ics_dt(part, p_params, custom_tzmap)
                if parsed is None:
                    continue
                ex_val, ex_all_day, ex_tz = parsed
                if ex_all_day and isinstance(ex_val, date) and not isinstance(ex_val, datetime):
                    cur_event.exdates_date.add(ex_val)
                elif isinstance(ex_val, datetime):
                    cur_event.exdates_utc_min.add(_to_utc_minute(ex_val, ex_tz))
                    cur_event.exdates_date.add(ex_val.date())
        elif p_name == "RECURRENCE-ID":
            parsed = _parse_ics_dt(p_val, p_params, custom_tzmap)
            if parsed is not None:
                rid_val, rid_all_day, rid_tz = parsed
                if rid_all_day and isinstance(rid_val, date) and not isinstance(rid_val, datetime):
                    cur_event.recurrence_id_date = rid_val
                elif isinstance(rid_val, datetime):
                    cur_event.recurrence_id_utc_min = _to_utc_minute(rid_val, rid_tz)
                    cur_event.recurrence_id_date = rid_val.date()

    return IcsCalendar(name=cal_name, events=events, custom_tzmap=custom_tzmap)


# --- Recurrence expansion ---


def _days_in_month(year: int, month: int) -> int:
    return cal_mod.monthrange(year, month)[1]


def _month_candidates(
    year: int,
    month: int,
    rule: _RRule,
    fallback_day: int,
) -> list[int]:
    dim = _days_in_month(year, month)
    days: set[int] = set()
    if rule.by_monthday:
        for md in rule.by_monthday:
            day_num = md if md > 0 else (dim + 1 + md)
            if 1 <= day_num <= dim:
                days.add(day_num)
    if rule.by_day:
        for ord_val, wd in rule.by_day:
            matching = [d for d in range(1, dim + 1) if date(year, month, d).weekday() == wd]
            if not matching:
                continue
            if ord_val is None:
                days.update(matching)
            elif ord_val > 0 and ord_val <= len(matching):
                days.add(matching[ord_val - 1])
            elif ord_val < 0 and abs(ord_val) <= len(matching):
                days.add(matching[ord_val])
    if not rule.by_monthday and not rule.by_day:
        if 1 <= fallback_day <= dim:
            days.add(fallback_day)
    return sorted(days)


def _iter_occurrence_dates(
    start_date: date,
    rule: _RRule,
    win_start: date,
    win_end: date,
) -> list[date]:
    results: list[date] = []
    emitted_count = 0
    steps = 0
    interval = max(1, rule.interval)
    until_d = rule.until_date
    if until_d is None and rule.until_utc is not None:
        until_d = rule.until_utc.date() + timedelta(days=1)

    def _accept(d: date) -> bool:
        nonlocal emitted_count
        if d < start_date:
            return True
        if until_d is not None and d > until_d:
            return False
        emitted_count += 1
        if d >= win_start and d <= win_end:
            results.append(d)
        if rule.count is not None and emitted_count >= rule.count:
            return False
        if len(results) >= MAX_OCCURRENCES_PER_EVENT:
            return False
        if d > win_end:
            return False
        return True

    if rule.freq == "DAILY":
        if rule.count is None and start_date < win_start:
            jump = max(0, (win_start - start_date).days // interval - 1)
            cur = start_date + timedelta(days=jump * interval)
        else:
            cur = start_date
        while steps < MAX_RRULE_STEPS:
            steps += 1
            if not _accept(cur):
                break
            try:
                cur = cur + timedelta(days=interval)
            except OverflowError:
                break

    elif rule.freq == "WEEKLY":
        target_wds = sorted({wd for _ord, wd in rule.by_day}) if rule.by_day else [start_date.weekday()]
        week_start_offset = (start_date.weekday() - rule.wkst) % 7
        base_week = start_date - timedelta(days=week_start_offset)
        if rule.count is None and base_week < win_start:
            jump = max(0, (win_start - base_week).days // (7 * interval) - 1)
            cur_week = base_week + timedelta(days=jump * 7 * interval)
        else:
            cur_week = base_week
        while steps < MAX_RRULE_STEPS:
            steps += 1
            if cur_week > win_end or (until_d is not None and cur_week > until_d):
                break
            day_offsets = sorted((wd - rule.wkst) % 7 for wd in target_wds)
            done = False
            for off in day_offsets:
                try:
                    cand = cur_week + timedelta(days=off)
                except OverflowError:
                    done = True
                    break
                if cand < start_date:
                    continue
                if not _accept(cand):
                    done = True
                    break
            if done:
                break
            try:
                cur_week = cur_week + timedelta(days=7 * interval)
            except OverflowError:
                break

    elif rule.freq == "MONTHLY":
        start_ym = start_date.year * 12 + (start_date.month - 1)
        win_ym = win_start.year * 12 + (win_start.month - 1)
        if rule.count is None and start_ym < win_ym:
            jump = max(0, (win_ym - start_ym) // interval - 1)
            cur_ym = start_ym + jump * interval
        else:
            cur_ym = start_ym
        while steps < MAX_RRULE_STEPS:
            steps += 1
            year, m_zero = divmod(cur_ym, 12)
            month = m_zero + 1
            if year > 9999:
                break
            if rule.by_month and month not in rule.by_month:
                cur_ym += interval
                continue
            month_start = date(year, month, 1)
            if month_start > win_end or (until_d is not None and month_start > until_d):
                break
            done = False
            for dom in _month_candidates(year, month, rule, start_date.day):
                cand = date(year, month, dom)
                if cand < start_date:
                    continue
                if not _accept(cand):
                    done = True
                    break
            if done:
                break
            cur_ym += interval

    elif rule.freq == "YEARLY":
        if rule.count is None and start_date.year < win_start.year:
            jump = max(0, (win_start.year - start_date.year) // interval - 1)
            year = start_date.year + jump * interval
        else:
            year = start_date.year
        months = sorted(set(rule.by_month)) if rule.by_month else [start_date.month]
        while steps < MAX_RRULE_STEPS and year <= 9999:
            steps += 1
            if date(year, 1, 1) > win_end or (
                until_d is not None and date(year, 1, 1) > until_d
            ):
                break
            done = False
            for month in months:
                for dom in _month_candidates(year, month, rule, start_date.day):
                    cand = date(year, month, dom)
                    if cand < start_date:
                        continue
                    if not _accept(cand):
                        done = True
                        break
                if done:
                    break
            if done:
                break
            year += interval

    return results


def _event_duration(raw: _RawEvent) -> timedelta:
    if raw.end is not None and raw.start is not None:
        if raw.all_day and isinstance(raw.start, date) and isinstance(raw.end, date):
            delta = raw.end - raw.start
            return delta if delta > timedelta(0) else timedelta(days=1)
        if isinstance(raw.start, datetime) and isinstance(raw.end, datetime):
            delta = raw.end - raw.start
            return delta if delta >= timedelta(0) else timedelta(0)
    if raw.duration is not None:
        return raw.duration
    return timedelta(days=1) if raw.all_day else timedelta(0)


def expand_calendar(
    cal: IcsCalendar,
    range_start: date,
    range_end: date,
    colour: Rgba,
    display_tz: tzinfo,
) -> dict[date, list[CalendarEvent]]:
    """Expand an ``IcsCalendar`` into display-timezone events grouped by local ``date``."""
    out: dict[date, list[CalendarEvent]] = {}
    if range_end < range_start:
        return out

    range_start_min = day_number(range_start) * DAY_MIN
    range_end_min = (day_number(range_end) + 1) * DAY_MIN
    pad_start = range_start - timedelta(days=2)
    pad_end = range_end + timedelta(days=2)

    # Track RECURRENCE-ID overrides (including cancelled single instances).
    overrides_date: set[tuple[str, date]] = set()
    overrides_utc: set[tuple[str, int]] = set()
    for ev in cal.events:
        if ev.uid and ev.recurrence_id_date is not None:
            overrides_date.add((ev.uid, ev.recurrence_id_date))
        if ev.uid and ev.recurrence_id_utc_min is not None:
            overrides_utc.add((ev.uid, ev.recurrence_id_utc_min))

    total_emitted = 0

    def _add_occurrence(
        ev: _RawEvent,
        occ_start_min: int,
        occ_end_min: int,
    ) -> None:
        nonlocal total_emitted
        if total_emitted >= MAX_EVENTS_PER_FEED:
            return
        if occ_end_min < range_start_min or occ_start_min >= range_end_min:
            return
        if occ_end_min == occ_start_min and (
            occ_start_min < range_start_min or occ_start_min >= range_end_min
        ):
            return

        if ev.all_day:
            first_day_idx = max(day_number(range_start), occ_start_min // DAY_MIN)
            last_day_idx = min(
                day_number(range_end),
                max(occ_start_min, occ_end_min - 1) // DAY_MIN,
            )
        else:
            first_day_idx = max(day_number(range_start), occ_start_min // DAY_MIN)
            eff_end = occ_end_min - 1 if occ_end_min > occ_start_min else occ_start_min
            last_day_idx = min(day_number(range_end), eff_end // DAY_MIN)

        item = CalendarEvent(
            title=ev.summary or "(No title)",
            start=occ_start_min,
            end=occ_end_min,
            all_day=ev.all_day,
            colour=colour,
            feed_name=cal.name,
            location=ev.location,
        )
        for day_idx in range(first_day_idx, last_day_idx + 1):
            d_obj = day_from_number(day_idx)
            if d_obj is None:
                continue
            bucket = out.setdefault(d_obj, [])
            if len(bucket) < MAX_EVENTS_PER_DAY:
                bucket.append(item)
        total_emitted += 1

    for ev in cal.events:
        if total_emitted >= MAX_EVENTS_PER_FEED:
            break
        if ev.cancelled or ev.start is None:
            continue

        dur = _event_duration(ev)
        if ev.all_day and isinstance(ev.start, date):
            base_date = ev.start.date() if isinstance(ev.start, datetime) else ev.start
            if ev.rrule is None or ev.recurrence_id_date is not None:
                occ_dates = [base_date]
            else:
                # Pad start backward by event duration so multi-day occurrences starting before range_start appear.
                dur_days = max(0, dur.days)
                occ_dates = _iter_occurrence_dates(
                    base_date,
                    ev.rrule,
                    pad_start - timedelta(days=dur_days),
                    pad_end,
                )
            for occ_d in occ_dates:
                if ev.rrule is not None and ev.recurrence_id_date is None:
                    if occ_d in ev.exdates_date:
                        continue
                    if ev.uid and (ev.uid, occ_d) in overrides_date:
                        continue
                start_min = day_number(occ_d) * DAY_MIN
                end_min = start_min + max(DAY_MIN, int(dur.total_seconds() // 60))
                _add_occurrence(ev, start_min, end_min)
        elif isinstance(ev.start, datetime):
            src_tz = ev.src_tz or local_tzinfo()
            wall_time = dt_time(ev.start.hour, ev.start.minute, ev.start.second)
            base_date = ev.start.date()
            dur_days = max(0, dur.days + (1 if dur.seconds > 0 else 0))

            if ev.rrule is None or ev.recurrence_id_utc_min is not None or ev.recurrence_id_date is not None:
                occ_dates = [base_date]
            else:
                occ_dates = _iter_occurrence_dates(
                    base_date,
                    ev.rrule,
                    pad_start - timedelta(days=dur_days),
                    pad_end,
                )

            for occ_d in occ_dates:
                occ_dt = datetime.combine(occ_d, wall_time, tzinfo=src_tz)
                utc_dt = occ_dt.astimezone(timezone.utc)
                if ev.rrule is not None and ev.rrule.until_utc is not None:
                    if utc_dt > ev.rrule.until_utc:
                        continue
                utc_min = day_number(utc_dt.date()) * DAY_MIN + utc_dt.hour * 60 + utc_dt.minute
                if ev.rrule is not None and ev.recurrence_id_utc_min is None:
                    if occ_d in ev.exdates_date or utc_min in ev.exdates_utc_min:
                        continue
                    if ev.uid and (
                        (ev.uid, utc_min) in overrides_utc
                        or (ev.uid, occ_d) in overrides_date
                    ):
                        continue

                disp_start = occ_dt.astimezone(display_tz)
                disp_end = (occ_dt + dur).astimezone(display_tz)
                start_min = day_number(disp_start.date()) * DAY_MIN + disp_start.hour * 60 + disp_start.minute
                end_min = day_number(disp_end.date()) * DAY_MIN + disp_end.hour * 60 + disp_end.minute
                if end_min < start_min:
                    end_min = start_min
                _add_occurrence(ev, start_min, end_min)

    for bucket in out.values():
        bucket.sort(key=lambda e: (not e.all_day, e.start, e.title.lower()))
    return out
