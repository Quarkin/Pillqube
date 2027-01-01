"""Opt-in synced lyrics lookup from LRCLIB and strict LRC parsing for Pillqube."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import json
import logging
import math
import re
import threading
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

from pillqube.core.constants import APP_NAME, APP_VERSION, MAX_JSON_RESPONSE_BYTES

logger = logging.getLogger(__name__)

LRCLIB_API_BASE = "https://lrclib.net/api"
DURATION_SLACK_MS = 3_000
REQUEST_TIMEOUT_S = 8.0
_U32_MAX = 0xFFFFFFFF

_OFFSET_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_TITLE_NOISE: tuple[str, ...] = (
    "official",
    "video",
    "audio",
    "lyric",
    "visuali",
    "remaster",
)
_SHORT_NOISE_WORDS: frozenset[str] = frozenset(("hd", "4k", "mv"))
_TITLE_SEPARATORS: tuple[str, ...] = (" - ", " – ", " — ")


@dataclass(frozen=True)
class LyricLine:
    """Single synced lyric entry with timestamp in milliseconds."""

    at_ms: int
    text: str


@dataclass(frozen=True)
class TrackQuery:
    """Track details used when querying LRCLIB."""

    key: tuple[str, str]  # (title, artist)
    album: str = ""
    duration_ms: int = 0


def _is_ascii_digits(text: str) -> bool:
    return bool(text) and all("0" <= ch <= "9" for ch in text)


def parse_stamp(text: str) -> Optional[int]:
    """Parse ``mm:ss``, ``mm:ss.x``, ``mm:ss.xx``, or ``mm:ss.xxx`` into ms."""
    mm_raw, sep, rest = text.partition(":")
    if not sep:
        return None
    mm_clean = mm_raw.strip()
    if not _is_ascii_digits(mm_clean) or rest.endswith("."):
        return None

    if "." in rest:
        ss_str, frac = rest.split(".", 1)
    else:
        ss_str, frac = rest, ""

    if not _is_ascii_digits(ss_str):
        return None
    ss = int(ss_str)
    if ss >= 60:
        return None
    if frac and not _is_ascii_digits(frac):
        return None

    if len(frac) == 0:
        frac_ms = 0
    elif len(frac) == 1:
        frac_ms = int(frac) * 100
    elif len(frac) == 2:
        frac_ms = int(frac) * 10
    else:
        frac_ms = int(frac[:3])

    total_ms = int(mm_clean) * 60_000 + ss * 1_000 + frac_ms
    if total_ms > _U32_MAX:
        return None
    return total_ms


def parse_lrc(raw_text: str) -> list[LyricLine]:
    """Parse LRC lyrics into sorted ``LyricLine`` entries, applying ``[offset:...]``."""
    out: list[LyricLine] = []
    offset_ms = 0
    cleaned = raw_text.lstrip("\ufeff")

    for raw_line in cleaned.splitlines():
        trimmed_line = raw_line.strip()
        if trimmed_line.lower().startswith("[offset:") and trimmed_line.endswith("]"):
            value = trimmed_line[len("[offset:") : -1].strip()
            if _OFFSET_INT_RE.fullmatch(value):
                offset_ms = int(value)
            continue

        rest = raw_line
        stamps: list[int] = []
        while True:
            leading = rest.lstrip()
            if not leading.startswith("["):
                break
            close_idx = leading.find("]")
            if close_idx == -1:
                break
            stamp_ms = parse_stamp(leading[1:close_idx])
            if stamp_ms is None:
                break
            stamps.append(stamp_ms)
            rest = leading[close_idx + 1 :]

        text = rest.strip()
        for stamp_ms in stamps:
            out.append(LyricLine(at_ms=stamp_ms, text=text))

    out.sort(key=lambda line: line.at_ms)

    # Positive LRC offsets move lyrics earlier; sort first so order at 0 ms holds.
    if offset_ms != 0:
        out = [
            LyricLine(
                at_ms=max(0, min(_U32_MAX, line.at_ms - offset_ms)),
                text=line.text,
            )
            for line in out
        ]
    return out


def current_line(lines: list[LyricLine], pos_ms: int) -> Optional[int]:
    """Return the index of the last lyric line started at or before ``pos_ms``."""
    if not lines:
        return None
    idx = bisect_right(lines, pos_ms, key=lambda line: line.at_ms)
    return (idx - 1) if idx > 0 else None


def _has_short_marker(inner: str) -> bool:
    buf: list[str] = []
    for ch in inner:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            if "".join(buf) in _SHORT_NOISE_WORDS:
                return True
            buf.clear()
    return bool(buf) and "".join(buf) in _SHORT_NOISE_WORDS


def strip_noise(text: str) -> str:
    """Remove bracketed video tags such as ``(Official Video)`` or ``[HD]``."""
    parts: list[str] = []
    rest = text
    while True:
        p_idx = rest.find("(")
        b_idx = rest.find("[")
        if p_idx == -1 and b_idx == -1:
            break
        if p_idx != -1 and (b_idx == -1 or p_idx < b_idx):
            open_idx = p_idx
            close_ch = ")"
        else:
            open_idx = b_idx
            close_ch = "]"

        close_idx = rest.find(close_ch, open_idx + 1)
        if close_idx == -1:
            # Skip unmatched opener so later valid noise tags still get stripped.
            parts.append(rest[: open_idx + 1])
            rest = rest[open_idx + 1 :]
            continue

        inner = rest[open_idx + 1 : close_idx].lower()
        parts.append(rest[:open_idx])
        if not _has_short_marker(inner) and not any(word in inner for word in _TITLE_NOISE):
            parts.append(rest[open_idx : close_idx + 1])
        rest = rest[close_idx + 1 :]

    parts.append(rest)
    return " ".join("".join(parts).split())


def clean_terms(title: str, artist: str) -> tuple[str, str]:
    """Extract ``(song, artist)`` from video-style titles for fallback lookup."""
    cleaned_title = strip_noise(title)
    if " | " in cleaned_title:
        cleaned_title = cleaned_title.split(" | ", 1)[0].strip()

    cleaned_artist = artist.strip()
    while cleaned_artist.lower().endswith(" - topic"):
        cleaned_artist = cleaned_artist[: -len(" - topic")].strip()
    if len(cleaned_artist) > 4 and cleaned_artist.lower().endswith("vevo"):
        cleaned_artist = cleaned_artist[:-4].strip()

    best_split: Optional[tuple[str, str]] = None
    for sep in _TITLE_SEPARATORS:
        if sep in cleaned_title:
            left, right = cleaned_title.split(sep, 1)
            if best_split is None or len(left) < len(best_split[0]):
                best_split = (left, right)

    if best_split is not None:
        cleaned_artist = best_split[0].strip()
        cleaned_title = best_split[1].strip()

    return (cleaned_title, cleaned_artist)


def _synced_from_entry(entry: Any) -> Optional[list[LyricLine]]:
    if not isinstance(entry, dict):
        return None
    raw_synced = entry.get("syncedLyrics")
    if not isinstance(raw_synced, str):
        return None
    lines = parse_lrc(raw_synced)
    return lines if lines else None


def _build_url(endpoint: str, params: dict[str, str]) -> str:
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{LRCLIB_API_BASE}/{endpoint}?{query}"


def _fetch_json(url: str) -> Any:
    """GET a JSON document from LRCLIB with a strict 4 MiB response cap."""
    if not url.startswith(f"{LRCLIB_API_BASE}/"):
        return None
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            if not resp.geturl().startswith(f"{LRCLIB_API_BASE}/"):
                logger.debug("LRCLIB redirected outside API base: %s", resp.geturl())
                return None
            raw = resp.read(MAX_JSON_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return None
        logger.debug("LRCLIB HTTP error %s for %s", exc.code, url)
        return None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.debug("LRCLIB request failed: %s", exc)
        return None

    if len(raw) > MAX_JSON_RESPONSE_BYTES:
        logger.debug("LRCLIB response exceeded size cap")
        return None

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.debug("LRCLIB JSON parse failed: %s", exc)
        return None


def _search(title: str, artist: str, duration_ms: int) -> list[LyricLine]:
    params: dict[str, str] = {"track_name": title}
    if artist:
        params["artist_name"] = artist
    hits = _fetch_json(_build_url("search", params))
    if not isinstance(hits, list):
        return []

    for hit in hits:
        if not isinstance(hit, dict):
            continue
        raw_dur = hit.get("duration")
        hit_dur_ms = (
            float(raw_dur) * 1000.0
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool)
            else 0.0
        )
        if not math.isfinite(hit_dur_ms):
            continue
        if duration_ms != 0 and abs(hit_dur_ms - duration_ms) > DURATION_SLACK_MS:
            continue
        lines = _synced_from_entry(hit)
        if lines is not None:
            return lines
    return []


def lookup(query: TrackQuery) -> list[LyricLine]:
    """Query LRCLIB by exact match, then search, then cleaned video title."""
    title, artist = query.key
    if not title:
        return []

    if artist and query.duration_ms > 0:
        exact_url = _build_url(
            "get",
            {
                "artist_name": artist,
                "track_name": title,
                "album_name": query.album,
                "duration": str(max(1, round(query.duration_ms / 1000.0))),
            },
        )
        exact_lines = _synced_from_entry(_fetch_json(exact_url))
        if exact_lines is not None:
            return exact_lines

    found = _search(title, artist, query.duration_ms)
    if found:
        return found

    cleaned_title, cleaned_artist = clean_terms(title, artist)
    if (cleaned_title, cleaned_artist) == (title, artist) or not cleaned_title:
        return []
    return _search(cleaned_title, cleaned_artist, query.duration_ms)


def fetch(
    query: TrackQuery,
    on_done: Callable[[list[LyricLine]], None],
) -> threading.Thread:
    """Look up lyrics on a daemon thread and deliver results on the GTK main loop."""

    def _worker() -> None:
        try:
            lines = lookup(query)
        except Exception as exc:  # noqa: BLE001
            logger.debug("lyrics lookup failed: %s", exc)
            lines = []

        try:
            from gi.repository import GLib
        except (ImportError, ValueError):
            on_done(lines)
            return

        def _deliver() -> bool:
            on_done(lines)
            return False

        GLib.idle_add(_deliver)

    thread = threading.Thread(target=_worker, name="pillqube-lyrics", daemon=True)
    thread.start()
    return thread
