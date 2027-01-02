"""Widgets panel: Open-Meteo weather, local drives, and countdown timer for Pillqube."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import cairo

try:
    import psutil
except ImportError:  # pragma: no cover - stdlib /proc/mounts fallback is built in
    psutil = None  # type: ignore[assignment]

from pillqube.app import PopupKind
from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba, TempUnit
from pillqube.core.constants import (
    APP_NAME,
    APP_VERSION,
    CONFIG_DIR,
    CONFIG_FILE,
    MAX_JSON_RESPONSE_BYTES,
    PanelId,
)
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Weather API constants (free, keyless Open-Meteo endpoints)
_GEO_HOST = "geocoding-api.open-meteo.com"
_GEO_PATH = "/v1/search"
_FORECAST_HOST = "api.open-meteo.com"
_FORECAST_PATH = "/v1/forecast"
_GEO_BASE = f"https://{_GEO_HOST}{_GEO_PATH}"
_FORECAST_BASE = f"https://{_FORECAST_HOST}{_FORECAST_PATH}"
_REQUEST_TIMEOUT_S = 8.0
_FRESH_MS = 30 * 60_000
_RETRY_MS = 20_000
_FORECAST_DAYS = 5

# Timer constants
_PRESET_MINUTES: tuple[int, ...] = (5, 15, 25, 60)
_TICK_MS = 1000
_RING_MAX_PX = 104.0
_RING_STROKE_PX = 6.0

# Drives constants
_MIB = 1024 * 1024
_GIB = 1024 * _MIB
_TIB = 1024 * _GIB
_MAX_WIDE_DRIVES = 2
_MAX_GRID_DRIVES = 4
_SKIP_FSTYPES: frozenset[str] = frozenset(
    (
        "tmpfs",
        "devtmpfs",
        "proc",
        "sysfs",
        "cgroup",
        "cgroup2",
        "squashfs",
        "overlay",
        "autofs",
        "nsfs",
        "debugfs",
        "tracefs",
        "securityfs",
        "pstore",
        "mqueue",
        "hugetlbfs",
        "ramfs",
        "iso9660",
        "devpts",
        "binfmt_misc",
        "configfs",
        "fusectl",
        "bpf",
        "nfs",
        "nfs4",
        "cifs",
        "smbfs",
        "sshfs",
        "fuse.sshfs",
        "fuse.gvfsd-fuse",
        "fuse.portal",
        "davfs",
        "efivarfs",
    )
)
_SKIP_MOUNTS: frozenset[str] = frozenset(("/boot/efi", "/boot", "/recovery"))

# Countries defaulting to Fahrenheit when [widgets] units = "auto"
_FAHRENHEIT_COUNTRIES: frozenset[str] = frozenset(
    ("US", "BS", "KY", "LR", "PW", "FM", "MH", "PR", "GU", "VI", "AS", "MP")
)

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _now_ms() -> int:
    """Return uptime milliseconds including time spent suspended (matches timer.rs)."""
    if hasattr(time, "CLOCK_BOOTTIME"):
        try:
            return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
        except OSError:
            pass
    return time.monotonic_ns() // 1_000_000


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


# --- Weather types & helpers ---


class Sky(str, Enum):
    CLEAR = "clear"
    PARTLY = "partly"
    CLOUDY = "cloudy"
    FOG = "fog"
    DRIZZLE = "drizzle"
    RAIN = "rain"
    SNOW = "snow"
    STORM = "storm"


class Trouble(str, Enum):
    NO_SUCH_PLACE = "no_such_place"
    OFFLINE = "offline"


@dataclass(frozen=True)
class GeoPlace:
    label: str
    name: str
    country: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class DayAhead:
    day: date
    sky: Sky
    high: float
    low: float


@dataclass(frozen=True)
class Report:
    place: str
    country: str
    now: float
    feels: float
    sky: Sky
    words: str
    is_day: bool
    days: list[DayAhead]


def _wmo_to_sky(code: int) -> tuple[Sky, str]:
    if code == 0:
        return (Sky.CLEAR, "Clear")
    if code in (1, 2):
        return (Sky.PARTLY, "Partly cloudy")
    if code == 3:
        return (Sky.CLOUDY, "Cloudy")
    if code in (45, 48):
        return (Sky.FOG, "Fog")
    if code in (51, 53, 55, 56, 57):
        return (Sky.DRIZZLE, "Drizzle")
    if code in (61, 63, 65, 66, 67, 80, 81, 82):
        return (Sky.RAIN, "Rain")
    if code in (71, 73, 75, 77, 85, 86):
        return (Sky.SNOW, "Snow")
    if code in (95, 96, 99):
        return (Sky.STORM, "Thunderstorm")
    return (Sky.CLOUDY, "Cloudy")


def use_fahrenheit(units: TempUnit, country_code: str) -> bool:
    if units is TempUnit.FAHRENHEIT:
        return True
    if units is TempUnit.CELSIUS:
        return False
    return country_code.strip().upper() in _FAHRENHEIT_COUNTRIES


def _convert_temp(celsius: float, fahrenheit: bool) -> float:
    return (celsius * 9.0 / 5.0 + 32.0) if fahrenheit else celsius


def format_degrees(celsius: float, fahrenheit: bool) -> str:
    return f"{round(_convert_temp(celsius, fahrenheit))}°"


def format_degrees_unit(celsius: float, fahrenheit: bool) -> str:
    suffix = "F" if fahrenheit else "C"
    return f"{round(_convert_temp(celsius, fahrenheit))}°{suffix}"


def is_stale(asked_ms: Optional[int], failed: bool, now_ms: int) -> bool:
    keep = _RETRY_MS if failed else _FRESH_MS
    return asked_ms is None or (now_ms - asked_ms) >= keep


def _is_finite_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_open_meteo_url(url: str) -> Optional[str]:
    if not url or any(ch.isspace() for ch in url) or "\x00" in url:
        return None
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    host = parsed.hostname
    if (host == _GEO_HOST and parsed.path == _GEO_PATH) or (
        host == _FORECAST_HOST and parsed.path == _FORECAST_PATH
    ):
        return url
    return None


class _OpenMeteoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        safe = _validate_open_meteo_url(newurl)
        if safe is None:
            raise urllib.error.URLError("Rejected unsafe weather redirect")
        return super().redirect_request(req, fp, code, msg, headers, safe)


_HTTP_OPENER = urllib.request.build_opener(_OpenMeteoRedirectHandler())


def _http_get_json(url: str) -> Optional[Any]:
    safe_url = _validate_open_meteo_url(url)
    if safe_url is None:
        return None
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with _HTTP_OPENER.open(req, timeout=_REQUEST_TIMEOUT_S) as resp:
            raw = resp.read(MAX_JSON_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.debug("weather request failed: %s", exc)
        return None

    if not raw or len(raw) > MAX_JSON_RESPONSE_BYTES:
        return None
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _search_places(query: str) -> tuple[list[GeoPlace], Optional[Trouble]]:
    parts = [p.strip() for p in query.split(",") if p.strip()]
    if not parts:
        return ([], Trouble.NO_SUCH_PLACE)
    city = parts[0]
    qualifiers = [p.lower() for p in parts[1:]]

    encoded = urllib.parse.quote(city, safe="")
    url = f"{_GEO_BASE}?name={encoded}&count=8&language=en&format=json"
    data = _http_get_json(url)
    if not isinstance(data, dict):
        return ([], Trouble.OFFLINE)

    results = data.get("results")
    if not isinstance(results, list) or not results:
        return ([], Trouble.NO_SUCH_PLACE)

    places: list[GeoPlace] = []
    seen_labels: set[str] = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        lat = item.get("latitude")
        lon = item.get("longitude")
        if not isinstance(name, str) or not name.strip():
            continue
        if not (_is_finite_num(lat) and _is_finite_num(lon)):
            continue
        admin1 = item.get("admin1") if isinstance(item.get("admin1"), str) else ""
        country_name = item.get("country") if isinstance(item.get("country"), str) else ""
        country_code = (
            item.get("country_code") if isinstance(item.get("country_code"), str) else ""
        )
        label = ", ".join(p for p in (name.strip(), admin1.strip(), country_name.strip()) if p)
        if label.lower() in seen_labels:
            continue
        seen_labels.add(label.lower())
        places.append(
            GeoPlace(
                label=label,
                name=name.strip(),
                country=country_code.strip().upper(),
                latitude=float(lat),
                longitude=float(lon),
            )
        )

    if not places:
        return ([], Trouble.NO_SUCH_PLACE)

    if qualifiers:
        matched = [
            p
            for p in places
            if all(q in p.label.lower() or q == p.country.lower() for q in qualifiers)
        ]
        if matched:
            return (matched[:6], None)
    return (places[:6], None)


def _fetch_forecast_for(geo: GeoPlace) -> tuple[Optional[Report], Optional[Trouble]]:
    url = (
        f"{_FORECAST_BASE}"
        f"?latitude={geo.latitude:.4f}&longitude={geo.longitude:.4f}"
        "&current=temperature_2m,apparent_temperature,weather_code,is_day"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min"
        f"&timezone=auto&forecast_days={_FORECAST_DAYS + 1}"
    )
    data = _http_get_json(url)
    if not isinstance(data, dict):
        return (None, Trouble.OFFLINE)

    current = data.get("current")
    daily = data.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, dict):
        return (None, Trouble.OFFLINE)

    temp_now = current.get("temperature_2m")
    feels = current.get("apparent_temperature", temp_now)
    code_now = current.get("weather_code", 3)
    is_day_raw = current.get("is_day", 1)
    if not (_is_finite_num(temp_now) and _is_finite_num(feels)):
        return (None, Trouble.OFFLINE)

    sky_now, words_now = _wmo_to_sky(
        int(code_now) if _is_finite_num(code_now) else 3
    )
    is_day = bool(is_day_raw) if isinstance(is_day_raw, (bool, int)) else True

    times = daily.get("time")
    codes = daily.get("weather_code")
    highs = daily.get("temperature_2m_max")
    lows = daily.get("temperature_2m_min")
    days: list[DayAhead] = []
    if all(isinstance(seq, list) for seq in (times, codes, highs, lows)):
        count = min(len(times), len(codes), len(highs), len(lows))
        for idx in range(count):
            t_str = times[idx]
            hi = highs[idx]
            lo = lows[idx]
            cd = codes[idx]
            if not (isinstance(t_str, str) and _is_finite_num(hi) and _is_finite_num(lo)):
                continue
            try:
                parsed_day = date.fromisoformat(t_str[:10])
            except ValueError:
                continue
            day_sky, _ = _wmo_to_sky(int(cd) if _is_finite_num(cd) else 3)
            days.append(DayAhead(day=parsed_day, sky=day_sky, high=float(hi), low=float(lo)))

    return (
        Report(
            place=geo.label,
            country=geo.country,
            now=float(temp_now),
            feels=float(feels),
            sky=sky_now,
            words=words_now,
            is_day=is_day,
            days=days,
        ),
        None,
    )


def _fetch_weather_by_query(
    place_query: str,
    known_geo: Optional[GeoPlace],
) -> tuple[Optional[Report], Optional[Trouble]]:
    geo = known_geo
    if geo is None:
        matches, err = _search_places(place_query)
        if err is not None:
            return (None, err)
        if not matches:
            return (None, Trouble.NO_SUCH_PLACE)
        geo = matches[0]
    return _fetch_forecast_for(geo)


# --- Drives helpers ---


@dataclass(frozen=True)
class Drive:
    name: str
    mount: str
    free_text: str
    used_frac: float  # 0.0 .. 1.0


def _format_free_space(byte_count: int) -> str:
    safe = max(0, int(byte_count))
    if safe < _GIB:
        return f"{safe // _MIB} MB"
    if safe < 10 * _GIB:
        return f"{safe / float(_GIB):.1f} GB"
    if safe < _TIB:
        return f"{safe / float(_GIB):.0f} GB"
    return f"{safe / float(_TIB):.1f} TB"


def _friendly_mount_name(mount: str) -> str:
    if mount == "/":
        return "System"
    if mount == "/home":
        return "Home"
    leaf = Path(mount).name
    return leaf if leaf else mount


def _unescape_mount(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _read_local_drives() -> list[Drive]:
    candidates: list[tuple[str, str]] = []  # (device, mountpoint)
    if psutil is not None:
        try:
            for part in psutil.disk_partitions(all=False):
                if part.fstype.lower() in _SKIP_FSTYPES:
                    continue
                if not part.device.startswith("/dev/"):
                    continue
                if "/loop" in part.device or part.mountpoint.startswith("/snap/"):
                    continue
                candidates.append((part.device, part.mountpoint))
        except Exception:  # noqa: BLE001
            candidates.clear()

    if not candidates:
        try:
            mounts_text = Path("/proc/mounts").read_text(
                encoding="utf-8", errors="replace"
            )
            for line in mounts_text.splitlines():
                cols = line.split()
                if len(cols) < 3:
                    continue
                dev = _unescape_mount(cols[0])
                mount = _unescape_mount(cols[1])
                fstype = cols[2].lower()
                if fstype in _SKIP_FSTYPES or not dev.startswith("/dev/"):
                    continue
                if "/loop" in dev or mount.startswith("/snap/"):
                    continue
                candidates.append((dev, mount))
        except OSError:
            return []

    # Deduplicate bind mounts / Btrfs subvolumes per device, preferring "/" or shortest path.
    best_by_dev: dict[str, str] = {}
    for dev, mount in candidates:
        prev = best_by_dev.get(dev)
        if prev is None or mount == "/" or (prev != "/" and len(mount) < len(prev)):
            best_by_dev[dev] = mount

    pairs = [
        (dev, mount)
        for dev, mount in best_by_dev.items()
        if mount not in _SKIP_MOUNTS
    ]
    if not pairs and best_by_dev:
        pairs = list(best_by_dev.items())

    drives: list[Drive] = []
    for _dev, mount in pairs:
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        unit = st.f_frsize or st.f_bsize
        total = st.f_blocks * unit
        if total <= 0:
            continue
        free = min(st.f_bavail, st.f_blocks) * unit
        used_blocks = max(0, st.f_blocks - min(st.f_bfree, st.f_blocks))
        frac = max(0.0, min(1.0, (used_blocks * unit) / float(total)))
        drives.append(
            Drive(
                name=_friendly_mount_name(mount),
                mount=mount,
                free_text=_format_free_space(free),
                used_frac=frac,
            )
        )

    def _sort_key(d: Drive) -> tuple[int, str]:
        if d.mount == "/":
            return (0, d.mount)
        if d.mount == "/home":
            return (1, d.mount)
        return (2, d.mount.lower())

    drives.sort(key=_sort_key)
    return drives


# --- Timer state machine ---


class TimerStateKind(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"


@dataclass(frozen=True)
class TimerState:
    kind: TimerStateKind = TimerStateKind.IDLE
    minutes: int = 0
    total_ms: int = 0
    end_ms: int = 0
    paused_left_ms: int = 0
    run_id: int = 0

    def left_ms(self, now_ms: int) -> Optional[int]:
        if self.kind is TimerStateKind.RUNNING:
            return max(0, self.end_ms - now_ms)
        if self.kind is TimerStateKind.PAUSED:
            return max(0, self.paused_left_ms)
        if self.kind is TimerStateKind.DONE:
            return 0
        return None

    def fraction(self, now_ms: int) -> float:
        if self.total_ms <= 0:
            return 0.0
        left = self.left_ms(now_ms)
        if left is None:
            return 0.0
        return max(0.0, min(1.0, left / float(self.total_ms)))

    def start(self, minutes: int, now_ms: int) -> TimerState:
        mins = max(1, int(minutes))
        total = mins * 60_000
        return TimerState(
            kind=TimerStateKind.RUNNING,
            minutes=mins,
            total_ms=total,
            end_ms=now_ms + total,
            paused_left_ms=0,
            run_id=self.run_id + 1,
        )

    def pause_or_resume(self, now_ms: int) -> TimerState:
        if self.kind is TimerStateKind.RUNNING:
            return TimerState(
                kind=TimerStateKind.PAUSED,
                minutes=self.minutes,
                total_ms=self.total_ms,
                end_ms=0,
                paused_left_ms=max(0, self.end_ms - now_ms),
                run_id=self.run_id + 1,
            )
        if self.kind is TimerStateKind.PAUSED:
            return TimerState(
                kind=TimerStateKind.RUNNING,
                minutes=self.minutes,
                total_ms=self.total_ms,
                end_ms=now_ms + self.paused_left_ms,
                paused_left_ms=0,
                run_id=self.run_id + 1,
            )
        return self

    def finish(self, run_id: int) -> Optional[TimerState]:
        if self.kind is not TimerStateKind.RUNNING or self.run_id != run_id:
            return None
        return TimerState(
            kind=TimerStateKind.DONE,
            minutes=self.minutes,
            total_ms=self.total_ms,
            end_ms=0,
            paused_left_ms=0,
            run_id=self.run_id,
        )

    def stop(self) -> TimerState:
        return TimerState(run_id=self.run_id + 1)


def format_left_ms(ms: int) -> str:
    total_s = math.ceil(max(0, ms) / 1000.0)
    hours, rem = divmod(total_s, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


# --- Quote-aware comment-preserving TOML updater for [widgets] ---


def _scan_multiline_state(line: str, current: Optional[str]) -> Optional[str]:
    i = 0
    n = len(line)
    quote: Optional[str] = None
    while i < n:
        if current is not None:
            if current == '"""' and line[i] == "\\":
                i += 2
                continue
            if line.startswith(current, i):
                current = None
                i += 3
                continue
            i += 1
            continue
        ch = line[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "#":
            break
        if line.startswith('"""', i):
            current = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            current = "'''"
            i += 3
            continue
        if ch in ('"', "'"):
            quote = ch
        i += 1
    return current


def _split_comment(text: str) -> tuple[str, str]:
    quote: Optional[str] = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return (text[:i], text[i:])
        i += 1
    return (text, "")


def _format_toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def _format_toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cannot serialize non-finite float: {value!r}")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_scalar(x) for x in value) + "]"
    raise ValueError(f"unsupported TOML type: {type(value).__name__}")


def _dump_toml(table: dict[str, Any]) -> str:
    lines: list[str] = []

    def _emit(prefix: list[str], mapping: dict[str, Any], header: bool) -> None:
        scalars = []
        subs = []
        arrs = []
        for k, v in mapping.items():
            if isinstance(v, dict):
                subs.append((k, v))
            elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                arrs.append((k, v))
            else:
                scalars.append((k, v))
        if header and (scalars or not (subs or arrs)):
            if lines:
                lines.append("")
            lines.append("[" + ".".join(_format_toml_key(p) for p in prefix) + "]")
        for k, v in scalars:
            lines.append(f"{_format_toml_key(k)} = {_format_toml_scalar(v)}")
        for k, v in subs:
            _emit([*prefix, k], v, True)
        for k, items in arrs:
            hdr = ".".join(_format_toml_key(p) for p in (*prefix, k))
            for entry in items:
                if lines:
                    lines.append("")
                lines.append(f"[[{hdr}]]")
                _emit([*prefix, k], entry, False)

    _emit([], table, False)
    return "\n".join(lines) + ("\n" if lines else "")


def _save_widgets_key(key: str, value: str) -> bool:
    """Save ``[widgets] <key> = "<value>"`` to ``config.toml`` safely."""
    clean_val = _CTRL_CHARS_RE.sub("", value).strip()
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for widgets.%s: %s", key, exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    quoted = json.dumps(clean_val, ensure_ascii=False)
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(.+)$")

    out: list[str] = []
    in_multiline: Optional[str] = None
    current_section = ""
    found_section = False
    replaced = False

    for raw_line in lines:
        ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else "")
        )
        line = raw_line[: len(raw_line) - len(ending)]

        if in_multiline is not None:
            in_multiline = _scan_multiline_state(line, in_multiline)
            out.append(raw_line)
            continue

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == "widgets" and not replaced:
                out.append(f"{key} = {quoted}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "widgets":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "widgets" and not replaced:
            km = key_re.match(line)
            if km:
                _val, comment = _split_comment(km.group(2))
                suffix = f" {comment}" if comment else ""
                out.append(f"{km.group(1)}{quoted}{suffix}{ending}")
                replaced = True
                continue

        in_multiline = _scan_multiline_state(line, in_multiline)
        out.append(raw_line)

    if current_section == "widgets" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"{key} = {quoted}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[widgets]{newline}{key} = {quoted}{newline}")

    candidate = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        parsed_new = config_mod.parse(candidate)
        if key == "place":
            actual = parsed_new.widgets.place
        elif key == "units":
            actual = parsed_new.widgets.units.value
        else:
            actual = str(getattr(parsed_new.widgets, key))
        if actual != clean_val:
            raise config_mod.ConfigError("mismatch after in-place edit")
        updated = candidate
    except (config_mod.ConfigError, AttributeError):
        if config_mod.tomllib is None:
            return False
        try:
            raw_tbl = config_mod.tomllib.loads(body)
        except Exception:  # noqa: BLE001
            return False
        sec = raw_tbl.setdefault("widgets", {})
        if not isinstance(sec, dict):
            raw_tbl["widgets"] = {}
            sec = raw_tbl["widgets"]
        sec[key] = clean_val
        try:
            updated = _dump_toml(raw_tbl)
            config_mod.parse(updated)
        except (ValueError, config_mod.ConfigError):
            return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not save widgets.%s: %s", key, exc)
        return False


# --- Cairo Sky Icon & Timer Ring ---


class _SkyIcon(Gtk.DrawingArea):
    """Crisp vector weather glyph drawn with Cairo."""

    def __init__(self, size_px: int, sky: Sky = Sky.PARTLY, is_day: bool = True) -> None:
        super().__init__()
        self._sky = sky
        self._is_day = is_day
        self._size = size_px
        self.set_size_request(size_px, size_px)
        self.connect("draw", self._on_draw)

    def set_sky(self, sky: Sky, is_day: bool = True) -> None:
        if sky is not self._sky or is_day != self._is_day:
            self._sky = sky
            self._is_day = is_day
            self.queue_draw()

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        side = min(aw, ah)
        if side <= 4.0:
            return False

        scale = side / 64.0
        ox = (aw - side) / 2.0
        oy = (ah - side) / 2.0
        cr.save()
        cr.translate(ox, oy)
        cr.scale(scale, scale)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        sky = self._sky
        if sky is Sky.CLEAR:
            if self._is_day:
                self._draw_sun(cr, 32.0, 32.0, 12.0, rays=True)
            else:
                self._draw_moon(cr, 32.0, 32.0, 14.0)
        elif sky is Sky.PARTLY:
            if self._is_day:
                self._draw_sun(cr, 40.0, 22.0, 9.5, rays=True)
            else:
                self._draw_moon(cr, 40.0, 22.0, 9.5)
            self._draw_cloud(cr, 28.0, 39.0, 1.0, (0.94, 0.96, 0.99, 0.96))
        elif sky is Sky.CLOUDY:
            self._draw_cloud(cr, 38.0, 27.0, 0.72, (0.76, 0.80, 0.86, 0.88))
            self._draw_cloud(cr, 28.0, 39.0, 0.95, (0.92, 0.94, 0.98, 0.95))
        elif sky is Sky.FOG:
            self._draw_cloud(cr, 32.0, 26.0, 0.85, (0.85, 0.88, 0.92, 0.88))
            cr.set_source_rgba(0.82, 0.86, 0.92, 0.75)
            cr.set_line_width(3.6)
            for y, x0, x1 in ((41.0, 14.0, 50.0), (49.0, 18.0, 46.0)):
                cr.move_to(x0, y)
                cr.line_to(x1, y)
                cr.stroke()
        elif sky is Sky.DRIZZLE:
            self._draw_cloud(cr, 32.0, 27.0, 0.95, (0.88, 0.91, 0.96, 0.95))
            cr.set_source_rgba(0.45, 0.76, 1.0, 0.95)
            cr.set_line_width(2.8)
            for x in (22.0, 32.0, 42.0):
                cr.move_to(x, 42.0)
                cr.line_to(x - 2.5, 49.0)
                cr.stroke()
        elif sky is Sky.RAIN:
            self._draw_cloud(cr, 32.0, 26.0, 0.95, (0.82, 0.86, 0.93, 0.95))
            cr.set_source_rgba(0.32, 0.68, 1.0, 0.98)
            cr.set_line_width(3.4)
            for x, y in ((20.0, 40.0), (31.0, 43.0), (42.0, 40.0)):
                cr.move_to(x, y)
                cr.line_to(x - 4.0, y + 11.0)
                cr.stroke()
        elif sky is Sky.SNOW:
            self._draw_cloud(cr, 32.0, 26.0, 0.95, (0.91, 0.94, 0.99, 0.95))
            cr.set_source_rgba(0.84, 0.93, 1.0, 0.98)
            for x, y in ((21.0, 44.0), (32.0, 49.0), (43.0, 44.0), (26.5, 53.0), (38.0, 53.0)):
                cr.arc(x, y, 2.7, 0.0, math.tau)
                cr.fill()
        elif sky is Sky.STORM:
            self._draw_cloud(cr, 32.0, 25.0, 0.96, (0.64, 0.68, 0.76, 0.96))
            cr.set_source_rgba(1.0, 0.82, 0.25, 1.0)
            cr.move_to(35.0, 35.0)
            cr.line_to(26.0, 47.0)
            cr.line_to(33.0, 47.0)
            cr.line_to(29.0, 58.0)
            cr.line_to(41.0, 43.0)
            cr.line_to(33.5, 43.0)
            cr.close_path()
            cr.fill()

        cr.restore()
        return False

    @staticmethod
    def _draw_sun(cr: cairo.Context, cx: float, cy: float, r: float, *, rays: bool) -> None:
        cr.set_source_rgba(1.0, 0.79, 0.24, 1.0)
        if rays:
            cr.set_line_width(3.2)
            inner = r + 4.0
            outer = r + 8.5
            for idx in range(8):
                ang = idx * (math.tau / 8.0)
                cr.move_to(cx + math.cos(ang) * inner, cy + math.sin(ang) * inner)
                cr.line_to(cx + math.cos(ang) * outer, cy + math.sin(ang) * outer)
            cr.stroke()
        cr.arc(cx, cy, r, 0.0, math.tau)
        cr.fill()

    @staticmethod
    def _draw_moon(cr: cairo.Context, cx: float, cy: float, r: float) -> None:
        cr.push_group()
        cr.set_source_rgba(0.95, 0.91, 0.68, 1.0)
        cr.arc(cx, cy, r, 0.0, math.tau)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.arc(cx + r * 0.45, cy - r * 0.30, r * 0.85, 0.0, math.tau)
        cr.fill()
        cr.pop_group_to_source()
        cr.paint()

    @staticmethod
    def _draw_cloud(
        cr: cairo.Context,
        cx: float,
        cy: float,
        scale: float,
        rgba: tuple[float, float, float, float],
    ) -> None:
        cr.save()
        cr.translate(cx, cy)
        cr.scale(scale, scale)
        cr.set_source_rgba(*rgba)
        cr.arc(-11.0, 1.5, 9.0, 0.0, math.tau)
        cr.arc(1.0, -4.5, 11.5, 0.0, math.tau)
        cr.arc(12.5, 2.0, 8.5, 0.0, math.tau)
        cr.rectangle(-11.0, 0.0, 23.5, 10.5)
        cr.fill()
        cr.restore()


class _TimerRing(Gtk.DrawingArea):
    """Circular countdown indicator drawn clockwise from 12 o'clock."""

    def __init__(self) -> None:
        super().__init__()
        self._fraction = 0.0
        self._label = "0:00"
        self._done = False
        self._theme = config_mod.Theme()
        self.set_size_request(76, 76)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.connect("draw", self._on_draw)

    def update(
        self,
        fraction: float,
        label: str,
        *,
        done: bool,
        theme: config_mod.Theme,
    ) -> None:
        self._fraction = max(0.0, min(1.0, fraction))
        self._label = label
        self._done = done
        self._theme = theme
        self.queue_draw()

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        ring = min(_RING_MAX_PX, aw, ah)
        if ring <= 14.0:
            return False

        cx = aw / 2.0
        cy = ah / 2.0
        radius = (ring - _RING_STROKE_PX) / 2.0
        accent = self._theme.accent
        text_col = self._theme.text

        cr.set_line_width(_RING_STROKE_PX)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)

        # Background track (full solid ring once finished)
        track_alpha = 1.0 if self._done else (0x30 / 255.0)
        cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, track_alpha)
        cr.arc(cx, cy, radius, 0.0, math.tau)
        cr.stroke()

        # Active remaining arc clockwise from 12 o'clock
        if not self._done and self._fraction > 0.0:
            start_ang = -math.pi / 2.0
            end_ang = start_ang + math.tau * self._fraction
            cr.set_source_rgba(accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 1.0)
            cr.arc(cx, cy, radius, start_ang, end_ang)
            cr.stroke()

        # Centered countdown or "Time's up" label (auto-fit inside ring)
        scale_k = ring / _RING_MAX_PX
        if self._done:
            font_sz = 13.0 * max(0.80, scale_k)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        else:
            base = 15.0 if len(self._label) > 5 else 19.0
            font_sz = base * max(0.72, scale_k)
            cr.select_font_face("Monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)

        inner_d = max(20.0, ring - 2.0 * _RING_STROKE_PX - 12.0)
        cr.set_font_size(font_sz)
        ext = cr.text_extents(self._label)
        if ext.x_advance > inner_d:
            font_sz = max(8.5, font_sz * (inner_d / ext.x_advance))
            cr.set_font_size(font_sz)
            ext = cr.text_extents(self._label)

        cr.set_source_rgba(
            text_col.r / 255.0,
            text_col.g / 255.0,
            text_col.b / 255.0,
            text_col.a / 255.0,
        )
        cr.move_to(cx - ext.x_advance / 2.0 - ext.x_bearing, cy + ext.height / 2.0 - 1.0)
        cr.show_text(self._label)
        return False


# --- Widgets Panel ---


class WidgetsPanel(BasePanel):
    """GTK 3 Widgets tab combining Weather, Drives, and a boot-time Timer."""

    panel_id = PanelId.WIDGETS

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._place = ""
        self._units = TempUnit.AUTO
        self._editing = False
        self._entry_focused = False
        self._finding = False
        self._waiting_weather = False
        self._choices: list[GeoPlace] = []
        self._resolved_cache: dict[str, GeoPlace] = {}
        self._report: Optional[Report] = None
        self._trouble: Optional[Trouble] = None
        self._search_trouble: Optional[Trouble] = None
        self._asked_ms: Optional[int] = None
        self._find_seq = 0
        self._weather_seq = 0

        self._drives: list[Drive] = []
        self._drives_seq = 0

        self._timer = TimerState()
        self._end_timer_id: Optional[int] = None
        self._tick_timer_id: Optional[int] = None
        self._finish_idle_id: Optional[int] = None
        self._stopped = False

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._drives_sig: Optional[tuple[Any, ...]] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached = False

        self._sync_cfg(reset_on_change=False)

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _sync_cfg(self, *, reset_on_change: bool = True) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        self._units = cfg.widgets.units
        new_place = cfg.widgets.place.strip()
        if new_place != self._place:
            self._place = new_place
            if reset_on_change:
                self._report = None
                self._trouble = None
                self._search_trouble = None
                self._asked_ms = None
                self._waiting_weather = False
                self._weather_seq += 1

    # --- CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        tile_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        btn_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        btn_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        entry_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2C)
        icon_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x18)

        css = f"""
        .pq-wg-tile {{
            background-color: {tile_bg.to_css()};
            border-radius: 16px;
            padding: 12px 13px;
        }}
        .pq-wg-head {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        .pq-wg-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-wg-body {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
        }}
        .pq-wg-temp-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 10px;
            padding: 0 2px;
            font-size: 34px;
            font-weight: 600;
        }}
        .pq-wg-temp-btn:hover {{
            background-color: {icon_hover.to_css()};
        }}
        .pq-wg-day-lbl {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
            font-weight: 600;
        }}
        .pq-wg-day-temp {{
            color: {theme.text.to_css()};
            font-size: 10.5px;
            font-weight: 600;
        }}
        .pq-wg-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            min-width: 22px;
            min-height: 22px;
            padding: 0;
        }}
        .pq-wg-icon-btn:hover {{
            background-color: {icon_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-wg-entry-wrap {{
            background-color: {btn_bg.to_css()};
            border-radius: 15px;
            padding: 2px 12px;
            min-height: 28px;
        }}
        .pq-wg-entry-wrap:focus-within {{
            background-color: {entry_active.to_css()};
        }}
        .pq-wg-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 12px;
            padding: 0;
        }}
        .pq-wg-choice {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 11px;
            padding: 3px 10px;
            font-size: 11.5px;
            min-height: 22px;
        }}
        .pq-wg-choice:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-wg-drive-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            border: none;
            border-radius: 9px;
            padding: 6px 8px;
        }}
        .pq-wg-drive-btn:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-wg-bar trough {{
            background-color: {icon_hover.to_css()};
            border-radius: 2px;
            min-height: 4px;
        }}
        .pq-wg-bar progress {{
            background-color: {theme.accent.to_css()};
            border-radius: 2px;
            min-height: 4px;
        }}
        .pq-wg-min-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 13px;
            padding: 2px 6px;
            font-size: 12px;
            font-weight: 600;
            min-height: 20px;
        }}
        .pq-wg-min-btn:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-wg-round-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 16px;
            min-width: 32px;
            min-height: 32px;
            padding: 0;
        }}
        .pq-wg-round-btn:hover {{
            background-color: {btn_hover.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("widgets CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        weather_card = self._build_weather_card()
        drives_card = self._build_drives_card()
        timer_card = self._build_timer_card()

        root.pack_start(weather_card, True, True, 0)
        root.pack_start(drives_card, False, False, 0)
        root.pack_start(timer_card, False, False, 0)

        self._apply_css()
        root.show_all()
        self._refresh_weather_ui()
        self._refresh_drives_ui()
        self._refresh_timer_ui()
        return root

    def _build_weather_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.get_style_context().add_class("pq-wg-tile")
        card.set_size_request(210, -1)
        card.set_hexpand(True)

        self._weather_stack = Gtk.Stack()
        self._weather_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._weather_stack.set_vexpand(True)

        # Page 1: Active weather report
        report_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

        rep_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._place_lbl = Gtk.Label()
        self._place_lbl.get_style_context().add_class("pq-wg-head")
        self._place_lbl.set_xalign(0.0)
        self._place_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        edit_btn = Gtk.Button()
        edit_btn.set_relief(Gtk.ReliefStyle.NONE)
        edit_btn.set_focus_on_click(False)
        edit_btn.get_style_context().add_class("pq-wg-icon-btn")
        edit_btn.set_tooltip_text("Change location")
        edit_icon = Gtk.Image.new_from_icon_name("document-edit-symbolic", Gtk.IconSize.MENU)
        edit_icon.set_pixel_size(12)
        edit_btn.set_image(edit_icon)
        edit_btn.connect("clicked", self._on_edit_place_clicked)
        rep_head.pack_start(self._place_lbl, True, True, 0)
        rep_head.pack_end(edit_btn, False, False, 0)

        hero_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._temp_btn = Gtk.Button()
        self._temp_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._temp_btn.set_focus_on_click(False)
        self._temp_btn.get_style_context().add_class("pq-wg-temp-btn")
        self._temp_btn.set_tooltip_text("Switch °C / °F")
        self._temp_lbl = Gtk.Label(label="—")
        self._temp_lbl.set_xalign(0.0)
        self._temp_btn.add(self._temp_lbl)
        self._temp_btn.connect("clicked", self._on_switch_unit)
        self._hero_sky = _SkyIcon(52)
        hero_row.pack_start(self._temp_btn, True, True, 0)
        hero_row.pack_end(self._hero_sky, False, False, 0)

        self._cond_lbl = Gtk.Label()
        self._cond_lbl.get_style_context().add_class("pq-wg-body")
        self._cond_lbl.set_xalign(0.0)
        self._cond_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self._range_lbl = Gtk.Label()
        self._range_lbl.get_style_context().add_class("pq-wg-sub")
        self._range_lbl.set_xalign(0.0)
        self._range_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self._forecast_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._forecast_row.set_homogeneous(True)
        self._forecast_row.set_margin_top(6)
        self._day_cols: list[tuple[Gtk.Label, _SkyIcon, Gtk.Label]] = []
        for _ in range(_FORECAST_DAYS):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            col.set_halign(Gtk.Align.CENTER)
            d_lbl = Gtk.Label()
            d_lbl.get_style_context().add_class("pq-wg-day-lbl")
            d_sky = _SkyIcon(24)
            d_temp = Gtk.Label()
            d_temp.get_style_context().add_class("pq-wg-day-temp")
            col.pack_start(d_lbl, False, False, 0)
            col.pack_start(d_sky, False, False, 0)
            col.pack_start(d_temp, False, False, 0)
            self._forecast_row.pack_start(col, True, True, 0)
            self._day_cols.append((d_lbl, d_sky, d_temp))

        report_box.pack_start(rep_head, False, False, 0)
        report_box.pack_start(hero_row, False, False, 0)
        report_box.pack_start(self._cond_lbl, False, False, 0)
        report_box.pack_start(self._range_lbl, False, False, 0)
        report_box.pack_end(self._forecast_row, False, False, 0)
        self._weather_stack.add_named(report_box, "report")

        # Page 2: Ask for place / loading / error
        ask_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        ask_box.set_valign(Gtk.Align.CENTER)
        ask_sky = _SkyIcon(48, Sky.PARTLY, True)
        ask_sky.set_halign(Gtk.Align.CENTER)
        ask_title = Gtk.Label(label="Weather")
        ask_title.get_style_context().add_class("pq-wg-head")
        self._ask_note_lbl = Gtk.Label()
        self._ask_note_lbl.get_style_context().add_class("pq-wg-sub")
        self._ask_note_lbl.set_line_wrap(True)
        self._ask_note_lbl.set_justify(Gtk.Justification.CENTER)

        self._place_entry_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._place_entry_wrap.get_style_context().add_class("pq-wg-entry-wrap")
        self._place_entry_wrap.set_margin_top(6)
        self._place_entry = Gtk.Entry()
        self._place_entry.set_has_frame(False)
        self._place_entry.set_hexpand(True)
        self._place_entry.set_placeholder_text("Town or city")
        self._place_entry.get_style_context().add_class("pq-wg-entry")
        self._place_entry.connect("activate", self._on_place_activate)
        self._place_entry.connect("focus-in-event", self._on_place_focus_in)
        self._place_entry.connect("focus-out-event", self._on_place_focus_out)
        self._place_entry.connect("key-press-event", self._on_place_key_press)
        self._place_entry.show()
        self._place_entry_wrap.pack_start(self._place_entry, True, True, 0)
        self._place_entry_wrap.set_no_show_all(True)

        ask_box.pack_start(ask_sky, False, False, 0)
        ask_box.pack_start(ask_title, False, False, 0)
        ask_box.pack_start(self._ask_note_lbl, False, False, 0)
        ask_box.pack_start(self._place_entry_wrap, False, False, 2)
        self._weather_stack.add_named(ask_box, "ask")

        # Page 3: Place disambiguation ("Which one?") with cancel button
        places_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        places_head_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        places_head = Gtk.Label(label="Which one?")
        places_head.get_style_context().add_class("pq-wg-head")
        places_head.set_xalign(0.0)
        places_cancel = Gtk.Button()
        places_cancel.set_relief(Gtk.ReliefStyle.NONE)
        places_cancel.set_focus_on_click(False)
        places_cancel.get_style_context().add_class("pq-wg-icon-btn")
        places_cancel.set_tooltip_text("Cancel")
        cancel_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        cancel_icon.set_pixel_size(12)
        places_cancel.set_image(cancel_icon)
        places_cancel.connect("clicked", self._on_cancel_places)
        places_head_row.pack_start(places_head, True, True, 0)
        places_head_row.pack_end(places_cancel, False, False, 0)

        self._choices_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        choices_scroll = Gtk.ScrolledWindow()
        choices_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        choices_scroll.set_overlay_scrolling(True)
        choices_scroll.add(self._choices_list)
        places_box.pack_start(places_head_row, False, False, 0)
        places_box.pack_start(choices_scroll, True, True, 0)
        self._weather_stack.add_named(places_box, "places")

        card.pack_start(self._weather_stack, True, True, 0)
        return card

    def _build_drives_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.get_style_context().add_class("pq-wg-tile")
        card.set_size_request(152, -1)
        card.set_hexpand(False)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        title = Gtk.Label(label="Drives")
        title.get_style_context().add_class("pq-wg-head")
        title.set_xalign(0.0)
        self._drives_more_lbl = Gtk.Label()
        self._drives_more_lbl.get_style_context().add_class("pq-wg-sub")
        self._drives_more_lbl.set_xalign(1.0)
        self._drives_more_lbl.set_no_show_all(True)
        head.pack_start(title, True, True, 0)
        head.pack_end(self._drives_more_lbl, False, False, 0)

        self._drives_box = Gtk.Grid()
        self._drives_box.set_column_spacing(6)
        self._drives_box.set_row_spacing(6)
        self._drives_box.set_column_homogeneous(True)
        self._drives_box.set_row_homogeneous(True)
        self._drives_box.set_vexpand(True)

        card.pack_start(head, False, False, 0)
        card.pack_start(self._drives_box, True, True, 0)
        return card

    def _build_timer_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.get_style_context().add_class("pq-wg-tile")
        card.set_size_request(98, -1)
        card.set_hexpand(False)

        self._timer_stack = Gtk.Stack()
        self._timer_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._timer_stack.set_vexpand(True)

        # Page 1: Preset minutes list
        min_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        t_head = Gtk.Label(label="Timer")
        t_head.get_style_context().add_class("pq-wg-head")
        t_head.set_margin_bottom(2)
        min_box.pack_start(t_head, False, False, 0)
        for minutes in _PRESET_MINUTES:
            btn = Gtk.Button(label=f"{minutes} min")
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-wg-min-btn")
            btn.connect("clicked", self._on_start_timer, minutes)
            min_box.pack_start(btn, True, True, 0)
        self._timer_stack.add_named(min_box, "minutes")

        # Page 2: Active ring + controls
        ring_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._timer_ring = _TimerRing()

        ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl_row.set_halign(Gtk.Align.CENTER)

        self._pause_btn = Gtk.Button()
        self._pause_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._pause_btn.set_focus_on_click(False)
        self._pause_btn.get_style_context().add_class("pq-wg-round-btn")
        self._pause_btn.set_no_show_all(True)
        self._pause_icon = Gtk.Image.new_from_icon_name(
            "media-playback-pause-symbolic", Gtk.IconSize.MENU
        )
        self._pause_icon.set_pixel_size(13)
        self._pause_icon.show()
        self._pause_btn.set_image(self._pause_icon)
        self._pause_btn.connect("clicked", self._on_pause_or_resume)

        self._stop_btn = Gtk.Button()
        self._stop_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._stop_btn.set_focus_on_click(False)
        self._stop_btn.get_style_context().add_class("pq-wg-round-btn")
        self._stop_icon = Gtk.Image.new_from_icon_name(
            "window-close-symbolic", Gtk.IconSize.MENU
        )
        self._stop_icon.set_pixel_size(13)
        self._stop_btn.set_image(self._stop_icon)
        self._stop_btn.connect("clicked", self._on_stop_timer)

        ctrl_row.pack_start(self._pause_btn, False, False, 0)
        ctrl_row.pack_start(self._stop_btn, False, False, 0)

        ring_box.pack_start(self._timer_ring, True, True, 0)
        ring_box.pack_end(ctrl_row, False, False, 0)
        self._timer_stack.add_named(ring_box, "ring")

        card.pack_start(self._timer_stack, True, True, 0)
        return card

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._sync_cfg()
        self._theme_sig = None
        self._apply_css()
        self._maybe_fetch_weather()
        self._refresh_drives_async()
        # Catch up immediately if the system slept while the timer was running.
        if self._timer.kind is TimerStateKind.RUNNING:
            if (self._timer.left_ms(_now_ms()) or 0) <= 50:
                self._on_end_timer(self._timer.run_id)
            else:
                self._arm_end_timer()
        self._refresh_weather_ui()
        self._refresh_timer_ui()
        self._ensure_tick_timer()

    def on_close(self) -> None:
        super().on_close()
        self._stop_editing()
        self._stop_tick_timer()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_cfg()
            self._theme_sig = None
            self._apply_css()
            if self._is_open:
                self._maybe_fetch_weather()
                self._refresh_weather_ui()

    def holds_open(self) -> bool:
        return self._entry_focused or (
            self._widget is not None and self._place_entry.has_focus()
        )

    def countdown(self) -> Optional[str]:
        if self._timer.kind is not TimerStateKind.RUNNING:
            return None
        left = self._timer.left_ms(_now_ms())
        if left is None:
            return None
        if left <= 0:
            self._schedule_finish_check(self._timer.run_id)
            return None
        return format_left_ms(left)

    def shutdown(self) -> None:
        self._stopped = True
        self._weather_seq += 1
        self._find_seq += 1
        self._drives_seq += 1
        self._stop_tick_timer()
        self._cancel_end_timer()
        self._cancel_finish_idle()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Weather logic ---

    def _maybe_fetch_weather(self) -> None:
        if not self._place or self._waiting_weather:
            return
        if not is_stale(self._asked_ms, self._trouble is not None, _now_ms()):
            return
        self._asked_ms = _now_ms()
        self._waiting_weather = True
        self._weather_seq += 1
        seq = self._weather_seq
        query = self._place
        known = self._resolved_cache.get(query.lower())

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or seq != self._weather_seq:
                return
            self._waiting_weather = False
            if err is not None or not isinstance(result, tuple):
                self._trouble = Trouble.OFFLINE
            else:
                report, trouble = result
                if report is not None:
                    self._report = report
                    self._trouble = None
                else:
                    self._trouble = trouble or Trouble.OFFLINE
            self._refresh_weather_ui()

        run_background(lambda q=query, g=known: _fetch_weather_by_query(q, g), _done)

    def _save_place(self, label: str, geo: Optional[GeoPlace] = None) -> None:
        cleaned = _CTRL_CHARS_RE.sub("", label).strip()
        if not cleaned:
            return
        if geo is not None:
            self._resolved_cache[cleaned.lower()] = geo
        if _save_widgets_key("place", cleaned):
            self._place = cleaned
            self._report = None
            self._trouble = None
            self._search_trouble = None
            self._editing = False
            self._asked_ms = None
            self._waiting_weather = False
            self._weather_seq += 1
            self._choices.clear()
            if hasattr(self.app, "reload_config"):
                self.app.reload_config()
            self._maybe_fetch_weather()
        self._refresh_weather_ui()

    def _stop_editing(self) -> None:
        self._editing = False
        self._entry_focused = False
        self._finding = False
        self._find_seq += 1
        self._search_trouble = None
        self._choices.clear()
        if self._widget is not None:
            toplevel = self._widget.get_toplevel()
            if isinstance(toplevel, Gtk.Window) and self._place_entry.has_focus():
                toplevel.set_focus(None)
        self._refresh_weather_ui()

    def _refresh_weather_ui(self) -> None:
        if self._widget is None:
            return

        if self._choices:
            _clear_children(self._choices_list)
            for idx, place in enumerate(self._choices):
                btn = Gtk.Button()
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_focus_on_click(False)
                btn.get_style_context().add_class("pq-wg-choice")
                lbl = Gtk.Label(label=place.label)
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                btn.add(lbl)
                btn.connect("clicked", self._on_choose_place, idx)
                self._choices_list.pack_start(btn, False, False, 0)
            self._choices_list.show_all()
            self._weather_stack.set_visible_child_name("places")
            return

        if self._report is not None and not self._editing and not self._finding:
            rep = self._report
            fahr = use_fahrenheit(self._units, rep.country)
            self._place_lbl.set_text(rep.place)
            self._temp_lbl.set_text(format_degrees_unit(rep.now, fahr))
            self._hero_sky.set_sky(rep.sky, rep.is_day)
            self._cond_lbl.set_text(
                f"{rep.words}, feels like {format_degrees(rep.feels, fahr)}"
            )
            if rep.days:
                today_d = rep.days[0]
                self._range_lbl.set_text(
                    f"Today {format_degrees(today_d.low, fahr)} to {format_degrees(today_d.high, fahr)}"
                )
            else:
                self._range_lbl.set_text("")

            upcoming = rep.days[1 : 1 + _FORECAST_DAYS]
            for idx, (d_lbl, d_sky, d_temp) in enumerate(self._day_cols):
                col_widget = d_lbl.get_parent()
                if idx < len(upcoming):
                    day = upcoming[idx]
                    d_lbl.set_text(day.day.strftime("%a"))
                    d_sky.set_sky(day.sky, True)
                    d_temp.set_text(
                        f"{format_degrees(day.low, fahr)}–{format_degrees(day.high, fahr)}"
                    )
                    if col_widget is not None:
                        col_widget.show()
                elif col_widget is not None:
                    col_widget.hide()

            self._weather_stack.set_visible_child_name("report")
            return

        active_trouble = self._search_trouble if self._editing else self._trouble
        loading = self._finding or (self._waiting_weather and not self._editing)
        if loading:
            note = "Looking outside…"
        elif active_trouble is Trouble.NO_SUCH_PLACE:
            note = "No place by that name"
        elif active_trouble is Trouble.OFFLINE:
            note = "The weather service didn't answer"
        elif self._editing:
            note = "Press Enter to save"
        else:
            note = "Type your town to see it here"

        self._ask_note_lbl.set_text(note)
        self._place_entry.set_placeholder_text(self._place or "Town or city")
        if loading:
            self._place_entry_wrap.hide()
        else:
            self._place_entry_wrap.show()
        self._weather_stack.set_visible_child_name("ask")

    # --- Drives logic ---

    def _refresh_drives_async(self) -> None:
        if self._stopped:
            return
        self._drives_seq += 1
        seq = self._drives_seq

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or seq != self._drives_seq:
                return
            self._drives = list(result)
            self._refresh_drives_ui()

        run_background(_read_local_drives, _done)

    def _refresh_drives_ui(self) -> None:
        if self._widget is None:
            return
        sig = tuple((d.mount, d.name, d.free_text, round(d.used_frac, 2)) for d in self._drives)
        if sig == self._drives_sig:
            return
        self._drives_sig = sig

        _clear_children(self._drives_box)

        if not self._drives:
            self._drives_more_lbl.hide()
            empty = Gtk.Label(label="No drives found")
            empty.get_style_context().add_class("pq-wg-sub")
            self._drives_box.attach(empty, 0, 0, 1, 1)
            self._drives_box.show_all()
            return

        wide = len(self._drives) <= _MAX_WIDE_DRIVES
        limit = _MAX_WIDE_DRIVES if wide else _MAX_GRID_DRIVES
        shown = self._drives[:limit]
        left_out = len(self._drives) - len(shown)
        if left_out > 0:
            self._drives_more_lbl.set_text(f"+{left_out} more")
            self._drives_more_lbl.show()
        else:
            self._drives_more_lbl.hide()

        for idx, drive in enumerate(shown):
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-wg-drive-btn")
            btn.set_tooltip_text(drive.mount)

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            vbox.set_valign(Gtk.Align.CENTER)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            name_lbl = Gtk.Label(label=drive.name)
            name_lbl.get_style_context().add_class("pq-wg-body")
            name_lbl.set_xalign(0.0)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            free_text = f"{drive.free_text} free" if wide else drive.free_text
            free_lbl = Gtk.Label(label=free_text)
            free_lbl.get_style_context().add_class("pq-wg-sub")
            free_lbl.set_xalign(1.0)
            top.pack_start(name_lbl, True, True, 0)
            top.pack_end(free_lbl, False, False, 0)

            bar = Gtk.ProgressBar()
            bar.get_style_context().add_class("pq-wg-bar")
            bar.set_fraction(drive.used_frac)
            vbox.pack_start(top, False, False, 0)
            vbox.pack_start(bar, False, False, 0)
            btn.add(vbox)
            btn.connect("clicked", self._on_open_drive, drive.mount)

            if wide:
                self._drives_box.attach(btn, 0, idx, 1, 1)
            else:
                self._drives_box.attach(btn, idx % 2, idx // 2, 1, 1)

        self._drives_box.show_all()

    # --- Timer logic ---

    def _cancel_finish_idle(self) -> None:
        if self._finish_idle_id is not None:
            GLib.source_remove(self._finish_idle_id)
            self._finish_idle_id = None

    def _schedule_finish_check(self, run_id: int) -> None:
        if self._stopped or self._finish_idle_id is not None:
            return

        def _invoke() -> bool:
            self._finish_idle_id = None
            return self._on_end_timer(run_id)

        self._finish_idle_id = GLib.idle_add(_invoke)

    def _cancel_end_timer(self) -> None:
        if self._end_timer_id is not None:
            GLib.source_remove(self._end_timer_id)
            self._end_timer_id = None

    def _arm_end_timer(self) -> None:
        self._cancel_end_timer()
        if self._stopped or self._timer.kind is not TimerStateKind.RUNNING:
            return
        left = self._timer.left_ms(_now_ms()) or 0
        run_id = self._timer.run_id
        wait_ms = max(50, int(left))
        self._end_timer_id = GLib.timeout_add(
            wait_ms, lambda rid=run_id: self._on_end_timer(rid)
        )

    def _on_end_timer(self, run_id: int) -> bool:
        self._end_timer_id = None
        if self._stopped:
            return False
        if self._timer.kind is not TimerStateKind.RUNNING or self._timer.run_id != run_id:
            return False
        remaining = self._timer.left_ms(_now_ms()) or 0
        if remaining > 50:
            self._arm_end_timer()
            return False

        finished = self._timer.finish(run_id)
        if finished is None:
            return False
        self._timer = finished
        self._stop_tick_timer()
        self._cancel_finish_idle()

        push = getattr(self.app, "push_popup", None)
        if callable(push):
            push(
                PopupKind(
                    kind="note",
                    title="Time's up",
                    body=f"{finished.minutes} min timer finished",
                    icon_name="alarm-symbolic",
                    wait_allowed=True,
                )
            )
        display = Gdk.Display.get_default()
        if display is not None:
            try:
                display.beep()
            except Exception:  # noqa: BLE001
                pass
        self._refresh_timer_ui()
        return False

    def _ensure_tick_timer(self) -> None:
        if self._stopped or not self._is_open:
            self._stop_tick_timer()
            return
        if self._timer.kind is TimerStateKind.RUNNING:
            if self._tick_timer_id is None:
                self._tick_timer_id = GLib.timeout_add(_TICK_MS, self._on_tick)
        else:
            self._stop_tick_timer()

    def _stop_tick_timer(self) -> None:
        if self._tick_timer_id is not None:
            GLib.source_remove(self._tick_timer_id)
            self._tick_timer_id = None

    def _on_tick(self) -> bool:
        if self._stopped or not self._is_open or self._timer.kind is not TimerStateKind.RUNNING:
            self._tick_timer_id = None
            return False
        if (self._timer.left_ms(_now_ms()) or 0) <= 50:
            self._on_end_timer(self._timer.run_id)
            return False
        self._refresh_timer_ui()
        return True

    def _refresh_timer_ui(self) -> None:
        if self._widget is None:
            return
        if self._timer.kind is TimerStateKind.IDLE:
            self._timer_stack.set_visible_child_name("minutes")
            return

        now = _now_ms()
        done = self._timer.kind is TimerStateKind.DONE
        running = self._timer.kind is TimerStateKind.RUNNING
        label = "Time's up" if done else format_left_ms(self._timer.left_ms(now) or 0)
        frac = 1.0 if done else self._timer.fraction(now)
        self._timer_ring.update(frac, label, done=done, theme=self._theme())

        if done:
            self._pause_btn.hide()
            self._stop_icon.set_from_icon_name("object-select-symbolic", Gtk.IconSize.MENU)
            self._stop_btn.set_tooltip_text("Dismiss timer")
        else:
            self._pause_icon.set_from_icon_name(
                "media-playback-pause-symbolic" if running else "media-playback-start-symbolic",
                Gtk.IconSize.MENU,
            )
            self._pause_btn.set_tooltip_text("Pause" if running else "Resume")
            self._pause_btn.show()
            self._stop_icon.set_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
            self._stop_btn.set_tooltip_text("Stop timer")

        self._timer_stack.set_visible_child_name("ring")

    # --- Widget callbacks ---

    def _on_edit_place_clicked(self, _button: Gtk.Button) -> None:
        self._editing = True
        self._finding = False
        self._search_trouble = None
        self._choices.clear()
        self._place_entry.set_text("")
        self._refresh_weather_ui()

        def _focus() -> bool:
            if self._editing and self._widget is not None:
                self._place_entry.grab_focus()
            return False

        GLib.idle_add(_focus)

    def _on_place_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = True
        return False

    def _on_place_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = False
        return False

    def _on_place_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            self._stop_editing()
            return True
        return False

    def _on_cancel_places(self, _button: Gtk.Button) -> None:
        self._stop_editing()

    def _on_place_activate(self, entry: Gtk.Entry) -> None:
        text = _CTRL_CHARS_RE.sub("", entry.get_text()).strip()
        if not text:
            self._stop_editing()
            return
        self._entry_focused = False
        toplevel = entry.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and entry.has_focus():
            toplevel.set_focus(None)

        self._editing = True
        self._finding = True
        self._search_trouble = None
        self._choices.clear()
        self._find_seq += 1
        seq = self._find_seq
        self._refresh_weather_ui()

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or seq != self._find_seq:
                return
            self._finding = False
            if err is not None or not isinstance(result, tuple):
                self._search_trouble = Trouble.OFFLINE
                self._editing = True
                self._refresh_weather_ui()
                return
            matches, trouble = result
            if trouble is not None:
                self._search_trouble = trouble
                self._editing = True
                self._refresh_weather_ui()
                return
            if len(matches) > 1:
                self._choices = matches
                self._refresh_weather_ui()
            elif matches:
                self._save_place(matches[0].label, matches[0])
            else:
                self._search_trouble = Trouble.NO_SUCH_PLACE
                self._editing = True
                self._refresh_weather_ui()

        run_background(lambda q=text: _search_places(q), _done)

    def _on_choose_place(self, _button: Gtk.Button, index: int) -> None:
        if 0 <= index < len(self._choices):
            chosen = self._choices[index]
            self._save_place(chosen.label, chosen)

    def _on_switch_unit(self, _button: Gtk.Button) -> None:
        if self._report is None:
            return
        country = self._report.country
        target = (
            TempUnit.CELSIUS if use_fahrenheit(self._units, country) else TempUnit.FAHRENHEIT
        )
        if _save_widgets_key("units", target.value):
            self._units = target
            if hasattr(self.app, "reload_config"):
                self.app.reload_config()
            self._refresh_weather_ui()

    def _on_open_drive(self, _button: Gtk.Button, mount: str) -> None:
        if not os.path.isdir(mount):
            return
        try:
            Gio.AppInfo.launch_default_for_uri(Path(mount).as_uri(), None)
        except (GLib.Error, ValueError) as exc:
            logger.debug("could not open %s: %s", mount, exc)
            return
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _on_start_timer(self, _button: Gtk.Button, minutes: int) -> None:
        self._cancel_finish_idle()
        self._timer = self._timer.start(minutes, _now_ms())
        self._arm_end_timer()
        self._ensure_tick_timer()
        self._refresh_timer_ui()

    def _on_pause_or_resume(self, _button: Gtk.Button) -> None:
        self._cancel_finish_idle()
        self._timer = self._timer.pause_or_resume(_now_ms())
        if self._timer.kind is TimerStateKind.RUNNING:
            self._arm_end_timer()
        else:
            self._cancel_end_timer()
        self._ensure_tick_timer()
        self._refresh_timer_ui()

    def _on_stop_timer(self, _button: Gtk.Button) -> None:
        self._cancel_finish_idle()
        self._timer = self._timer.stop()
        self._cancel_end_timer()
        self._stop_tick_timer()
        self._refresh_timer_ui()
