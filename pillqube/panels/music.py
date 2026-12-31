"""Music panel: MPRIS playback, Cairo seek wave, art badge, volume, and live pill info."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

import cairo

from pillqube.app import LiveInfo
from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import CONFIG_DIR, CONFIG_FILE, PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Layout & animation constants
ART_PX = 88.0
ART_PAD_PX = 8.0
ART_CANVAS_PX = int(ART_PX + 2 * ART_PAD_PX)
ART_RADIUS = 16.0
ART_DECODE_PX = 192
MAX_ART_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap

FRAME_MS = 33
PRESS_MS = 260
WAVE_PERIOD_MS = 1400
WAVE_LEN = 17.0
WAVE_AMP = 3.2

CONTROLS_W = 156
CONTROLS_H = 62
CONTROLS_CY = 32.0
BUTTON_R = 22.0
PREV_FROM_RIGHT = 128.0
PLAY_FROM_RIGHT = 74.0
NEXT_FROM_RIGHT = 22.0
PLAY_R = 23.0
PLAY_LIGHT_R = PLAY_R + 5.0

EQ_REST = 0.55
GLOW_ALPHA = 0x48
PAUSED_SHADE = 0x5C
ON_ACCENT = Rgba(0x10, 0x10, 0x12, 0xFF)
WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)
PLAYER_DOTS_MAX = 6
DOT_STEP = 10.0

VOLUME_WHEEL_STEP = 0.02
LYRICS_CACHE_MAX = 20
MIN_LYRIC_DELAY_MS = 150
NO_LYRICS_TEXT = "No lyrics for this track"

POLL_ACTIVE_S = 1.5
POLL_OPEN_S = 1.0
POLL_IDLE_S = 3.0
CMD_TIMEOUT_S = 2.0

_FIELD_SEP = "\x1f"
_SAFE_PLAYER_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_KNOWN_APPS: tuple[tuple[str, str], ...] = (
    ("spotify", "Spotify"),
    ("chrome", "Chrome"),
    ("chromium", "Chromium"),
    ("brave", "Brave"),
    ("vivaldi", "Vivaldi"),
    ("opera", "Opera"),
    ("firefox", "Firefox"),
    ("rhythmbox", "Rhythmbox"),
    ("celluloid", "Celluloid"),
    ("vlc", "VLC"),
    ("mpv", "mpv"),
    ("elisa", "Elisa"),
    ("strawberry", "Strawberry"),
    ("clementine", "Clementine"),
    ("lollypop", "Lollypop"),
    ("audacious", "Audacious"),
    ("youtube", "YouTube"),
)
_LAUNCHER_DESKTOP_IDS: tuple[str, ...] = (
    "spotify.desktop",
    "com.spotify.Client.desktop",
    "org.gnome.Rhythmbox3.desktop",
    "vlc.desktop",
    "io.github.celluloid_player.Celluloid.desktop",
    "mpv.desktop",
    "org.kde.elisa.desktop",
    "org.strawberrymusicplayer.strawberry.desktop",
    "firefox.desktop",
    "chromium.desktop",
    "google-chrome.desktop",
    "brave-browser.desktop",
)


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class MusicAction(str, Enum):
    PLAY_PAUSE = "play_pause"
    NEXT = "next"
    PREV = "prev"
    SEEK = "seek"
    SWITCH = "switch"


@dataclass(frozen=True)
class LyricLine:
    at_ms: int
    text: str


@dataclass(frozen=True)
class MediaSnapshot:
    player_name: str = ""
    app_id: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    playing: bool = False
    position_ms: int = 0
    duration_ms: int = 0
    updated_at_ms: int = 0
    rate: float = 1.0
    art_url: str = ""
    art_path: str = ""
    no_seek: bool = False
    player_index: int = 0
    players: int = 0


@dataclass(frozen=True)
class AppVolume:
    sink_input_id: str
    key: str
    level: float
    muted: bool


@dataclass(frozen=True)
class _LastPlayed:
    title: str
    artist: str
    pixbuf: Optional[GdkPixbuf.Pixbuf]


# --- Pure helpers ---


def fmt_time(ms: int) -> str:
    total_s = max(0, int(ms) // 1000)
    hours, rem = divmod(total_s, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def left_ms(duration_ms: int, shown_ms: int) -> int:
    return max(0, (int(duration_ms) // 1000) - (int(shown_ms) // 1000)) * 1000


def app_name(app_id: str) -> str:
    if not app_id:
        return ""
    lower = app_id.lower()
    for token, label in _KNOWN_APPS:
        if token in lower:
            return label
    base = app_id.split(".instance", 1)[0].rsplit(".", 1)[-1]
    base = base.strip()
    return (base[0].upper() + base[1:].lower()) if base else ""


def valid_player_name(name: str) -> bool:
    return bool(name) and bool(_SAFE_PLAYER_RE.fullmatch(name)) and not name.startswith("-")


def ink_on(colour: Rgba) -> Rgba:
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return ON_ACCENT if lum >= 140.0 else WHITE


def wave_phase(now_ms: int) -> float:
    return ((now_ms % WAVE_PERIOD_MS) / float(WAVE_PERIOD_MS)) * math.tau


def press_glow(age_ms: int) -> Optional[float]:
    if age_ms < 0 or age_ms >= PRESS_MS:
        return None
    return 1.0 - (age_ms / float(PRESS_MS))


def eq_bars(phase: Optional[float]) -> tuple[float, float, float]:
    if phase is None:
        return (EQ_REST, EQ_REST, EQ_REST)
    return (
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 1.0 + 0.0)),
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 2.0 + 1.9)),
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 3.0 + 4.1)),
    )


def step_volume(current: float, steps: float) -> float:
    return _clamp(current + steps * VOLUME_WHEEL_STEP, 0.0, 1.0)


def estimate_position(snap: MediaSnapshot, now_ms: int) -> int:
    pos = snap.position_ms
    if snap.playing and snap.updated_at_ms > 0:
        elapsed = max(0, now_ms - snap.updated_at_ms)
        pos += int(elapsed * max(0.0, snap.rate))
    if snap.duration_ms > 0:
        pos = min(pos, snap.duration_ms)
    return max(0, pos)


def steady_position(last_ms: Optional[int], fresh_ms: int, playing: bool) -> int:
    """Prevent tiny backward jumps caused by polling jitter while playing."""
    if playing and last_ms is not None and 0 < (last_ms - fresh_ms) < 800:
        return last_ms
    return max(0, fresh_ms)


def current_line(lines: list[LyricLine], pos_ms: int) -> Optional[int]:
    idx: Optional[int] = None
    for i, line in enumerate(lines):
        if line.at_ms <= pos_ms:
            idx = i
        else:
            break
    return idx


def live_lyric(
    lines: list[LyricLine],
    pos_ms: int,
) -> tuple[Optional[str], Optional[int]]:
    if not lines:
        return (None, None)
    idx = current_line(lines, pos_ms)
    if idx is not None:
        text = lines[idx].text.strip() or None
        search_from = idx + 1
    else:
        text = None
        search_from = 0

    next_ms: Optional[int] = None
    for line in lines[search_from:]:
        if line.at_ms > pos_ms:
            next_ms = max(MIN_LYRIC_DELAY_MS, line.at_ms - pos_ms)
            break
    return (text, next_ms)


def _local_art_path(art_url: str) -> Optional[str]:
    if not art_url:
        return None
    parsed = urlparse(art_url)
    if parsed.scheme != "file":
        return None
    if parsed.netloc not in ("", "localhost"):
        return None
    raw_path = url2pathname(parsed.path)
    if not raw_path or "\x00" in raw_path:
        return None
    return raw_path


def _read_local_art_bytes(art_path: str) -> Optional[bytes]:
    try:
        st = os.stat(art_path)
        if not os.path.isfile(art_path) or st.st_size <= 0 or st.st_size > MAX_ART_BYTES:
            return None
        return Path(art_path).read_bytes()
    except OSError:
        return None


def _decode_art_pixbuf(
    raw_bytes: bytes,
    target_px: int = ART_DECODE_PX,
) -> tuple[Optional[GdkPixbuf.Pixbuf], Optional[Rgba]]:
    loader = GdkPixbuf.PixbufLoader()
    try:
        loader.write(raw_bytes)
        loader.close()
        pixbuf = loader.get_pixbuf()
    except GLib.Error as exc:
        logger.debug("album art decode failed: %s", exc)
        try:
            loader.close()
        except GLib.Error:
            pass
        return (None, None)

    if pixbuf is None:
        return (None, None)
    w, h = pixbuf.get_width(), pixbuf.get_height()
    if w <= 0 or h <= 0:
        return (None, None)

    side = min(w, h)
    ox = (w - side) // 2
    oy = (h - side) // 2
    cropped = pixbuf.new_subpixbuf(ox, oy, side, side)
    scaled = cropped.scale_simple(target_px, target_px, GdkPixbuf.InterpType.BILINEAR)
    if scaled is None:
        return (None, None)
    return (scaled, _extract_accent(scaled))


def _extract_accent(pixbuf: GdkPixbuf.Pixbuf) -> Optional[Rgba]:
    tiny = pixbuf.scale_simple(24, 24, GdkPixbuf.InterpType.BILINEAR)
    if tiny is None:
        return None
    pixels = tiny.get_pixels()
    stride = tiny.get_rowstride()
    n_ch = tiny.get_n_channels()
    w, h = tiny.get_width(), tiny.get_height()

    r_sum = g_sum = b_sum = w_sum = 0.0
    for y in range(h):
        row = y * stride
        for x in range(w):
            i = row + x * n_ch
            if n_ch >= 4 and pixels[i + 3] < 128:
                continue
            r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
            hi = max(r, g, b)
            lo = min(r, g, b)
            if hi < 40 or lo > 225:
                continue
            sat = (hi - lo) / float(hi)
            if sat < 0.18:
                continue
            weight = sat * sat
            r_sum += r * weight
            g_sum += g * weight
            b_sum += b * weight
            w_sum += weight

    if w_sum <= 0.0:
        return None
    return Rgba(
        max(0, min(255, round(r_sum / w_sum))),
        max(0, min(255, round(g_sum / w_sum))),
        max(0, min(255, round(b_sum / w_sum))),
        255,
    )


def _rounded_rect(
    cr: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
) -> None:
    if w <= 0 or h <= 0:
        return
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _set_rgba(cr: cairo.Context, colour: Rgba, alpha_override: Optional[float] = None) -> None:
    alpha = (colour.a / 255.0) if alpha_override is None else alpha_override
    cr.set_source_rgba(colour.r / 255.0, colour.g / 255.0, colour.b / 255.0, alpha)


def _save_config_bool(section: str, key: str, value: bool) -> bool:
    """Safely update a boolean TOML key while preserving existing comments."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for %s.%s: %s", section, key, exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    bool_toml = "true" if value else "false"
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)([^#\r\n]*)(#.*)?$")

    out: list[str] = []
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

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == section and not replaced:
                out.append(f"{key} = {bool_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == section:
                found_section = True
            out.append(raw_line)
            continue

        if current_section == section and not replaced:
            km = key_re.match(line)
            if km:
                comment = f" {km.group(3)}" if km.group(3) else ""
                out.append(f"{km.group(1)}{bool_toml}{comment}{ending}")
                replaced = True
                continue

        out.append(raw_line)

    if current_section == section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"{key} = {bool_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[{section}]{newline}{key} = {bool_toml}{newline}")

    updated = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid config write for %s.%s: %s", section, key, exc)
        return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not write config for %s.%s: %s", section, key, exc)
        return False


# --- Subprocess helpers (playerctl, pactl, gdbus) ---


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = CMD_TIMEOUT_S) -> Optional[str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_cmd_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _query_media(
    preferred: str,
    cycle_index: int,
) -> Optional[MediaSnapshot]:
    listing = _run_cmd(["playerctl", "-l"])
    if not listing:
        return None

    active_players: list[tuple[str, str]] = []
    for raw_name in listing.splitlines():
        name = raw_name.strip()
        if not valid_player_name(name):
            continue
        status = (_run_cmd(["playerctl", "-p", name, "status"]) or "").strip().lower()
        if status in ("playing", "paused"):
            active_players.append((name, status))

    if not active_players:
        return None

    selected_idx = 0
    pref_clean = preferred.strip().lower()
    if pref_clean:
        match = next(
            (i for i, (n, _s) in enumerate(active_players) if pref_clean in n.lower()),
            None,
        )
        if match is not None:
            selected_idx = match
        else:
            selected_idx = cycle_index % len(active_players)
    elif len(active_players) == 1:
        selected_idx = 0
    else:
        playing_indices = [i for i, (_n, s) in enumerate(active_players) if s == "playing"]
        if playing_indices:
            selected_idx = playing_indices[cycle_index % len(playing_indices)]
        else:
            selected_idx = cycle_index % len(active_players)

    player_name, status = active_players[selected_idx]
    fmt = _FIELD_SEP.join(
        ("{{title}}", "{{artist}}", "{{album}}", "{{mpris:length}}", "{{mpris:artUrl}}")
    )
    meta_raw = _run_cmd(["playerctl", "-p", player_name, "metadata", "--format", fmt])
    if meta_raw is None:
        return None

    parts = meta_raw.rstrip("\r\n").split(_FIELD_SEP)
    while len(parts) < 5:
        parts.append("")
    title = parts[0].replace("\n", " ").strip()
    artist = parts[1].replace("\n", " ").strip()
    album = parts[2].replace("\n", " ").strip()

    try:
        duration_ms = max(0, int(float(parts[3].strip())) // 1000) if parts[3].strip() else 0
    except ValueError:
        duration_ms = 0

    art_url = parts[4].strip()
    art_path = _local_art_path(art_url) or ""

    pos_raw = _run_cmd(["playerctl", "-p", player_name, "position"])
    if pos_raw is not None and pos_raw.strip():
        try:
            position_ms = max(0, int(float(pos_raw.strip()) * 1000.0))
            no_seek = duration_ms <= 0
        except ValueError:
            position_ms = 0
            no_seek = True
    else:
        position_ms = 0
        no_seek = True

    if duration_ms > 0:
        position_ms = min(position_ms, duration_ms)

    return MediaSnapshot(
        player_name=player_name,
        app_id=player_name,
        title=title,
        artist=artist,
        album=album,
        playing=(status == "playing"),
        position_ms=position_ms,
        duration_ms=duration_ms,
        updated_at_ms=_now_ms(),
        rate=1.0,
        art_url=art_url,
        art_path=art_path,
        no_seek=no_seek,
        player_index=selected_idx,
        players=len(active_players),
    )


def _send_player_action(player_name: str, action: MusicAction, seek_frac: float = 0.0, duration_ms: int = 0) -> None:
    if not valid_player_name(player_name):
        return
    if action is MusicAction.PLAY_PAUSE:
        _run_cmd(["playerctl", "-p", player_name, "play-pause"])
    elif action is MusicAction.NEXT:
        _run_cmd(["playerctl", "-p", player_name, "next"])
    elif action is MusicAction.PREV:
        _run_cmd(["playerctl", "-p", player_name, "previous"])
    elif action is MusicAction.SEEK and duration_ms > 0:
        target_s = (_clamp(seek_frac, 0.0, 1.0) * duration_ms) / 1000.0
        _run_cmd(["playerctl", "-p", player_name, "position", f"{target_s:.2f}"])


def _raise_player(player_name: str) -> None:
    if not valid_player_name(player_name):
        return
    _run_cmd(
        [
            "gdbus",
            "call",
            "--session",
            "--dest",
            f"org.mpris.MediaPlayer2.{player_name}",
            "--object-path",
            "/org/mpris/MediaPlayer2",
            "--method",
            "org.mpris.MediaPlayer2.Raise",
        ]
    )


def _read_master_volume() -> Optional[tuple[float, bool]]:
    vol_out = _run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    mute_out = _run_cmd(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if vol_out is None:
        return None
    match = re.search(r"(\d+)%", vol_out)
    if not match:
        return None
    level = _clamp(int(match.group(1)) / 100.0, 0.0, 1.0)
    muted = bool(mute_out and "yes" in mute_out.lower())
    return (level, muted)


def _list_sink_inputs() -> list[AppVolume]:
    out = _run_cmd(["pactl", "list", "sink-inputs"])
    if not out:
        return []
    inputs: list[AppVolume] = []
    cur_id: Optional[str] = None
    cur_name = ""
    cur_bin = ""
    cur_vol: Optional[float] = None
    cur_mute = False

    def _flush() -> None:
        if cur_id is not None and cur_vol is not None:
            key = (cur_bin or cur_name).lower()
            if key:
                inputs.append(AppVolume(cur_id, key, cur_vol, cur_mute))

    for line in out.splitlines():
        stripped = line.strip()
        m_id = re.match(r"^Sink Input #(\d+)$", stripped)
        if m_id:
            _flush()
            cur_id = m_id.group(1)
            cur_name = ""
            cur_bin = ""
            cur_vol = None
            cur_mute = False
            continue
        if cur_id is None:
            continue
        if stripped.startswith("Mute:"):
            cur_mute = "yes" in stripped.lower()
        elif stripped.startswith("Volume:"):
            m_pct = re.search(r"(\d+)%", stripped)
            if m_pct:
                cur_vol = _clamp(int(m_pct.group(1)) / 100.0, 0.0, 1.0)
        elif stripped.startswith("application.name ="):
            cur_name = stripped.split("=", 1)[1].strip().strip('"')
        elif stripped.startswith("application.process.binary ="):
            cur_bin = stripped.split("=", 1)[1].strip().strip('"')
    _flush()
    return inputs


def _find_player_volume(player_name: str) -> tuple[Optional[tuple[float, bool]], Optional[str]]:
    if player_name:
        needle = player_name.split(".instance", 1)[0].lower()
        for app in _list_sink_inputs():
            if needle and (needle in app.key or app.key in needle):
                return ((app.level, app.muted), app.sink_input_id)
    return (_read_master_volume(), None)


def _apply_pactl_volume(level: float, sink_input_id: Optional[str]) -> None:
    pct = max(0, min(100, round(_clamp(level, 0.0, 1.0) * 100)))
    if sink_input_id is not None:
        _run_cmd(["pactl", "set-sink-input-volume", sink_input_id, f"{pct}%"])
        if pct > 0:
            _run_cmd(["pactl", "set-sink-input-mute", sink_input_id, "0"])
    else:
        _run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"])
        if pct > 0:
            _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])


def _apply_pactl_mute(muted: bool, sink_input_id: Optional[str]) -> None:
    flag = "1" if muted else "0"
    if sink_input_id is not None:
        _run_cmd(["pactl", "set-sink-input-mute", sink_input_id, flag])
    else:
        _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", flag])


def _find_installed_players(preferred: str) -> list[Gio.DesktopAppInfo]:
    candidates: list[str] = []
    pref = preferred.strip()
    if pref:
        if pref.endswith(".desktop"):
            candidates.append(pref)
        else:
            candidates.append(f"{pref.lower()}.desktop")
    candidates.extend(_LAUNCHER_DESKTOP_IDS)

    found: list[Gio.DesktopAppInfo] = []
    seen_ids: set[str] = set()
    for desktop_id in candidates:
        if desktop_id in seen_ids:
            continue
        try:
            info = Gio.DesktopAppInfo.new(desktop_id)
        except (TypeError, GLib.Error):
            continue
        if info is None:
            continue
        seen_ids.add(desktop_id)
        found.append(info)
        if len(found) >= 6:
            break
    return found


# --- Music Panel ---


class MusicPanel(BasePanel):
    """GTK 3 music tab with MPRIS control, Cairo seek wave, art badge, and volume."""

    panel_id = PanelId.MUSIC

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._stopped = False

        self._snap: Optional[MediaSnapshot] = None
        self._last_sig: Optional[tuple[Any, ...]] = None
        self._last_played: Optional[_LastPlayed] = None
        self._art_path_loaded = ""
        self._art_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._art_accent: Optional[Rgba] = None
        self._accent_css_key: Optional[Rgba] = None

        self._preferred_player = ""
        self._cycle_index = 0
        self._lyrics_on = False
        self._closed_lyrics_on = False
        self._pin_closed_lyrics = False
        self._lyrics: deque[tuple[tuple[str, str], list[LyricLine]]] = deque(
            maxlen=LYRICS_CACHE_MAX
        )

        self._volume: Optional[tuple[float, bool]] = None
        self._sink_input_id: Optional[str] = None
        self._seek_drag: Optional[float] = None
        self._vol_drag: Optional[float] = None
        self._pressed: Optional[tuple[MusicAction, int]] = None
        self._hover_control: Optional[MusicAction] = None
        self._shown_pos: Optional[tuple[tuple[str, str], int]] = None

        self._anim_timer: Optional[int] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached = False

        self._read_music_cfg()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="pillqube-music-poll",
            daemon=True,
        )
        self._poll_thread.start()

    # --- Theme & config helpers ---

    def _read_music_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        m = cfg.music
        self._lyrics_on = bool(m.lyrics)
        self._closed_lyrics_on = bool(m.closed_lyrics)
        self._pin_closed_lyrics = bool(m.pin_closed_lyrics)
        with self._lock:
            self._preferred_player = m.player or ""

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _accent(self) -> Rgba:
        return self._art_accent if self._art_accent is not None else self._theme().accent

    def _apply_accent_css(self) -> None:
        accent = self._accent()
        if accent == self._accent_css_key:
            return
        self._accent_css_key = accent
        theme = self._theme()
        ink = ink_on(accent)
        faint = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x16)
        paused_bg = Rgba(accent.r, accent.g, accent.b, 0x26)
        css = f"""
        .pq-music-title {{
            color: {theme.text.to_css()};
            font-size: 17px;
            font-weight: 700;
        }}
        .pq-music-artist {{
            color: {accent.to_css()};
            font-size: 13px;
            font-weight: 600;
        }}
        .pq-music-time {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
            font-weight: 600;
            font-family: monospace;
        }}
        .pq-music-hint {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-music-chip {{
            background-image: none;
            background-color: {faint.to_css()};
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 9px;
            padding: 2px 8px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 18px;
        }}
        .pq-music-chip-btn:hover {{
            background-color: {Rgba(theme.text.r, theme.text.g, theme.text.b, 0x28).to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-music-paused {{
            background-color: {paused_bg.to_css()};
            color: {accent.to_css()};
            border-radius: 9px;
            padding: 2px 8px;
            font-size: 10.5px;
            font-weight: 600;
        }}
        .pq-music-pin-on {{
            background-image: none;
            background-color: {accent.to_css()};
            color: {ink.to_css()};
            border: none;
            border-radius: 9px;
            padding: 2px 8px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 18px;
        }}
        .pq-music-lyric-cur {{
            color: {theme.text.to_css()};
            font-size: 13.5px;
            font-weight: 700;
        }}
        .pq-music-lyric-next {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-music-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            padding: 2px;
            min-width: 22px;
            min-height: 22px;
        }}
        .pq-music-icon-btn:hover {{
            background-color: {faint.to_css()};
            color: {theme.text.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("music CSS update failed: %s", exc)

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

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(120)

        # Empty state page
        self._empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._empty_box.set_valign(Gtk.Align.CENTER)
        self._empty_box.set_halign(Gtk.Align.CENTER)
        self._empty_title = Gtk.Label(label="Nothing playing")
        self._empty_title.get_style_context().add_class("pq-title")
        self._empty_last = Gtk.Label()
        self._empty_last.get_style_context().add_class("pq-subtext")
        self._empty_last.set_ellipsize(Pango.EllipsizeMode.END)
        self._empty_last.set_max_width_chars(44)
        self._launchers_box = Gtk.FlowBox()
        self._launchers_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._launchers_box.set_column_spacing(6)
        self._launchers_box.set_row_spacing(6)
        self._launchers_box.set_max_children_per_line(6)
        self._launchers_box.set_halign(Gtk.Align.CENTER)
        self._empty_box.pack_start(self._empty_title, False, False, 0)
        self._empty_box.pack_start(self._empty_last, False, False, 0)
        self._empty_box.pack_start(self._launchers_box, False, False, 4)
        self._stack.add_named(self._empty_box, "empty")

        # Playing / paused view
        self._active_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._active_box.set_valign(Gtk.Align.CENTER)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

        # 1. Album art + equalizer badge
        self._art_area = Gtk.DrawingArea()
        self._art_area.set_size_request(ART_CANVAS_PX, ART_CANVAS_PX)
        self._art_area.set_valign(Gtk.Align.CENTER)
        self._art_area.connect("draw", self._draw_art)
        top_row.pack_start(self._art_area, False, False, 0)

        # 2. Title, artist, and chips
        mid_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        mid_col.set_valign(Gtk.Align.CENTER)
        mid_col.set_hexpand(True)

        self._title_lbl = Gtk.Label()
        self._title_lbl.get_style_context().add_class("pq-music-title")
        self._title_lbl.set_xalign(0.0)
        self._title_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self._artist_lbl = Gtk.Label()
        self._artist_lbl.get_style_context().add_class("pq-music-artist")
        self._artist_lbl.set_xalign(0.0)
        self._artist_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self._chips_box = Gtk.FlowBox()
        self._chips_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._chips_box.set_homogeneous(False)
        self._chips_box.set_column_spacing(6)
        self._chips_box.set_row_spacing(4)
        self._chips_box.set_max_children_per_line(4)
        self._chips_box.set_valign(Gtk.Align.CENTER)

        self._app_chip_btn = Gtk.Button()
        self._app_chip_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._app_chip_btn.set_focus_on_click(False)
        self._app_chip_btn.get_style_context().add_class("pq-music-chip")
        self._app_chip_btn.get_style_context().add_class("pq-music-chip-btn")
        self._app_chip_btn.connect("clicked", self._on_open_player_clicked)

        self._paused_lbl = Gtk.Label(label="Paused")
        self._paused_lbl.get_style_context().add_class("pq-music-paused")

        self._dots_area = Gtk.DrawingArea()
        self._dots_area.set_size_request(36, 20)
        self._dots_area.add_events(Gdk.EventMask.BUTTON_RELEASE_MASK)
        self._dots_area.connect("draw", self._draw_player_dots)
        self._dots_area.connect("button-release-event", self._on_switch_player)
        self._dots_area.set_tooltip_text("Switch active player")

        self._pin_btn = Gtk.Button()
        self._pin_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._pin_btn.set_focus_on_click(False)
        self._pin_btn.connect("clicked", self._on_toggle_pin_lyrics)

        for chip in (self._app_chip_btn, self._paused_lbl, self._dots_area, self._pin_btn):
            self._chips_box.add(chip)
        for child in self._chips_box.get_children():
            child.set_can_focus(False)

        mid_col.pack_start(self._title_lbl, False, False, 0)
        mid_col.pack_start(self._artist_lbl, False, False, 0)
        mid_col.pack_start(self._chips_box, False, False, 2)
        top_row.pack_start(mid_col, True, True, 0)

        # 3. Transport controls + volume slider
        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        right_col.set_valign(Gtk.Align.CENTER)
        right_col.set_size_request(CONTROLS_W, -1)

        self._controls_area = Gtk.DrawingArea()
        self._controls_area.set_size_request(CONTROLS_W, CONTROLS_H)
        self._controls_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self._controls_area.connect("draw", self._draw_controls)
        self._controls_area.connect("motion-notify-event", self._on_controls_motion)
        self._controls_area.connect("leave-notify-event", self._on_controls_leave)
        self._controls_area.connect("button-release-event", self._on_controls_click)
        right_col.pack_start(self._controls_area, False, False, 0)

        vol_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._mute_btn = Gtk.Button()
        self._mute_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._mute_btn.set_focus_on_click(False)
        self._mute_btn.get_style_context().add_class("pq-music-icon-btn")
        self._mute_icon = Gtk.Image.new_from_icon_name(
            "audio-volume-high-symbolic", Gtk.IconSize.MENU
        )
        self._mute_btn.set_image(self._mute_icon)
        self._mute_btn.connect("clicked", self._on_toggle_mute)

        self._vol_area = Gtk.DrawingArea()
        self._vol_area.set_size_request(90, 22)
        self._vol_area.set_hexpand(True)
        self._vol_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
        )
        self._vol_area.connect("draw", self._draw_volume_slider)
        self._vol_area.connect("button-press-event", self._on_vol_press)
        self._vol_area.connect("motion-notify-event", self._on_vol_motion)
        self._vol_area.connect("button-release-event", self._on_vol_release)
        self._vol_area.connect("scroll-event", self._on_vol_scroll)

        vol_row.pack_start(self._mute_btn, False, False, 0)
        vol_row.pack_start(self._vol_area, True, True, 0)
        self._vol_row = vol_row
        right_col.pack_start(vol_row, False, False, 0)
        top_row.pack_start(right_col, False, False, 0)

        self._active_box.pack_start(top_row, False, False, 0)

        # Seek bar + timestamps
        self._seek_area = Gtk.DrawingArea()
        self._seek_area.set_size_request(-1, 24)
        self._seek_area.set_hexpand(True)
        self._seek_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self._seek_area.connect("draw", self._draw_seek_bar)
        self._seek_area.connect("button-press-event", self._on_seek_press)
        self._seek_area.connect("motion-notify-event", self._on_seek_motion)
        self._seek_area.connect("button-release-event", self._on_seek_release)
        self._active_box.pack_start(self._seek_area, False, False, 0)

        time_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._time_elapsed = Gtk.Label(label="0:00")
        self._time_elapsed.get_style_context().add_class("pq-music-time")
        self._time_elapsed.set_xalign(0.0)
        self._time_hint = Gtk.Label()
        self._time_hint.get_style_context().add_class("pq-music-hint")
        self._time_hint.set_hexpand(True)
        self._time_left = Gtk.Label(label="-0:00")
        self._time_left.get_style_context().add_class("pq-music-time")
        self._time_left.set_xalign(1.0)
        time_row.pack_start(self._time_elapsed, False, False, 0)
        time_row.pack_start(self._time_hint, True, True, 0)
        time_row.pack_start(self._time_left, False, False, 0)
        self._active_box.pack_start(time_row, False, False, 0)

        # Synced lyrics block (activated once lyrics lookup is connected)
        self._lyrics_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._lyric_cur = Gtk.Label()
        self._lyric_cur.get_style_context().add_class("pq-music-lyric-cur")
        self._lyric_cur.set_ellipsize(Pango.EllipsizeMode.END)
        self._lyric_next = Gtk.Label()
        self._lyric_next.get_style_context().add_class("pq-music-lyric-next")
        self._lyric_next.set_ellipsize(Pango.EllipsizeMode.END)
        self._lyrics_box.pack_start(self._lyric_cur, False, False, 0)
        self._lyrics_box.pack_start(self._lyric_next, False, False, 0)
        self._active_box.pack_start(self._lyrics_box, False, False, 2)

        self._stack.add_named(self._active_box, "active")

        # Show children once so per-widget .hide() calls persist cleanly.
        self._stack.show_all()
        self._apply_accent_css()
        self._refresh_ui()
        return self._stack

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._read_music_cfg()
        if self._snap is None and self._widget is not None:
            self._rebuild_empty_launchers()
        self._wake_event.set()
        self._refresh_volume_async()
        self._refresh_ui()
        self._ensure_anim_timer()

    def on_close(self) -> None:
        super().on_close()
        self._seek_drag = None
        self._vol_drag = None
        self._hover_control = None
        self._stop_anim_timer()

    def on_rest(self) -> None:
        if not self._is_open and self._widget is not None:
            for child in self._launchers_box.get_children():
                self._launchers_box.remove(child)

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._read_music_cfg()
            if self._snap is None and self._is_open and self._widget is not None:
                self._rebuild_empty_launchers()
            self._wake_event.set()
            self._refresh_ui()
        elif event_name == "media_changed":
            self._apply_snapshot(payload)
        elif event_name == "lyrics_loaded" and isinstance(payload, tuple) and len(payload) == 2:
            key, lines = payload
            self.set_lyrics(key, lines)

    def set_lyrics(self, key: tuple[str, str], lines: list[LyricLine]) -> None:
        """Store fetched synced lyric lines for ``(title, artist)``."""
        self._lyrics = deque(
            (entry for entry in self._lyrics if entry[0] != key),
            maxlen=LYRICS_CACHE_MAX,
        )
        self._lyrics.append((key, list(lines)))
        self._refresh_ui()

    def tick_ms(self) -> Optional[int]:
        # MusicPanel animates its own Cairo DrawingAreas directly while open.
        return None

    def live(self) -> Optional[LiveInfo]:
        snap = self._snap
        if snap is None or not snap.playing:
            return None
        lines = self._lines_for((snap.title, snap.artist)) if (
            self._lyrics_on and self._closed_lyrics_on
        ) else None
        if lines is not None:
            lyric_text, next_ms = live_lyric(lines, estimate_position(snap, _now_ms()))
        else:
            lyric_text, next_ms = (None, None)
        return LiveInfo(
            title=snap.title,
            artist=snap.artist,
            playing=True,
            color=self._art_accent if self._art_accent is not None else Rgba(0xFF, 0xFF, 0xFF, 0xFF),
            art_path=snap.art_path or None,
            has_lyrics=bool(lines),
            lyric=lyric_text,
            next_lyric_ms=next_ms,
        )

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_anim_timer()
        self._stop_event.set()
        self._wake_event.set()
        self._poll_thread.join(timeout=1.5)
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Background MPRIS polling ---

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                pref = self._preferred_player
                cycle = self._cycle_index
            snap = _query_media(pref, cycle)
            art_bytes: Optional[bytes] = None
            if snap is not None and snap.art_path and snap.art_path != self._art_path_loaded:
                art_bytes = _read_local_art_bytes(snap.art_path)
            if self._stop_event.is_set():
                return
            GLib.idle_add(self._deliver_poll, snap, art_bytes)

            if self._is_open:
                wait_s = POLL_OPEN_S
            elif snap is not None:
                wait_s = POLL_ACTIVE_S
            else:
                wait_s = POLL_IDLE_S
            self._wake_event.wait(timeout=wait_s)
            self._wake_event.clear()

    def _deliver_poll(
        self,
        snap: Optional[MediaSnapshot],
        art_bytes: Optional[bytes],
    ) -> bool:
        if self._stopped:
            return False

        # Keep track of art bytes on UI thread so GdkPixbuf stays strictly main-thread.
        if snap is not None and snap.art_path != self._art_path_loaded:
            if art_bytes is not None:
                pixbuf, accent = _decode_art_pixbuf(art_bytes)
                self._art_pixbuf = pixbuf
                self._art_accent = accent
            else:
                self._art_pixbuf = None
                self._art_accent = None
            self._art_path_loaded = snap.art_path
        elif snap is None or not snap.art_path:
            if self._art_path_loaded:
                self._art_pixbuf = None
                self._art_accent = None
                self._art_path_loaded = ""

        sig = (
            None
            if snap is None
            else (
                snap.player_name,
                snap.title,
                snap.artist,
                snap.album,
                snap.playing,
                snap.duration_ms,
                snap.art_path,
                snap.no_seek,
                snap.player_index,
                snap.players,
            )
        )
        changed = sig != self._last_sig
        self._last_sig = sig

        if changed and hasattr(self.app, "emit_event"):
            self.app.emit_event("media_changed", snap)
        else:
            self._apply_snapshot(snap)
        return False

    def _apply_snapshot(self, snap: Optional[MediaSnapshot]) -> None:
        previous = self._snap
        if previous is not None and snap is None:
            self._last_played = _LastPlayed(
                title=previous.title,
                artist=previous.artist,
                pixbuf=self._art_pixbuf,
            )
            if self._is_open and self._widget is not None:
                self._rebuild_empty_launchers()

        track_changed = (
            previous is None
            or snap is None
            or previous.player_name != snap.player_name
            or previous.title != snap.title
            or previous.playing != snap.playing
        )
        self._snap = snap
        if track_changed:
            self._shown_pos = None
            if snap is not None and self._is_open:
                self._refresh_volume_async()

        self._refresh_ui()
        self._ensure_anim_timer()

    def _refresh_volume_async(self) -> None:
        snap = self._snap
        player = snap.player_name if snap is not None else ""

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or not isinstance(result, tuple):
                return
            vol, sink_id = result
            self._volume = vol
            self._sink_input_id = sink_id
            self._update_volume_widgets()

        run_background(lambda: _find_player_volume(player), _done)

    # --- UI updates ---

    def _lines_for(self, key: tuple[str, str]) -> Optional[list[LyricLine]]:
        for cached_key, lines in self._lyrics:
            if cached_key == key:
                return lines
        return None

    def _rebuild_empty_launchers(self) -> None:
        for child in self._launchers_box.get_children():
            self._launchers_box.remove(child)
        icons_only = bool(getattr(self.app.config.music, "icons_only", False)) if hasattr(
            self.app, "config"
        ) else False
        apps = _find_installed_players(self._preferred_player)
        for app_info in apps:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-music-chip")
            btn.get_style_context().add_class("pq-music-chip-btn")
            btn.set_tooltip_text(app_info.get_name())
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            gicon = app_info.get_icon()
            if gicon is not None:
                box.pack_start(
                    Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.MENU),
                    False,
                    False,
                    0,
                )
            if not icons_only:
                box.pack_start(Gtk.Label(label=app_info.get_name()), False, False, 0)
            btn.add(box)
            btn.connect("clicked", self._on_launch_app, app_info)
            self._launchers_box.add(btn)
        for child in self._launchers_box.get_children():
            child.set_can_focus(False)
        self._launchers_box.show_all()

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        self._apply_accent_css()
        snap = self._snap
        if snap is None:
            if self._last_played is not None and self._last_played.title:
                sub = (
                    f"{self._last_played.title} — {self._last_played.artist}"
                    if self._last_played.artist
                    else self._last_played.title
                )
                self._empty_last.set_text(f"Last played: {sub}")
                self._empty_last.show()
            else:
                self._empty_last.hide()
            self._stack.set_visible_child_name("empty")
            return

        self._stack.set_visible_child_name("active")
        self._title_lbl.set_text(snap.title or "Unknown title")
        friendly = app_name(snap.app_id)
        if snap.artist:
            self._artist_lbl.set_text(snap.artist)
            if friendly:
                self._app_chip_btn.set_label(friendly)
                self._app_chip_btn.set_tooltip_text(f"Open {friendly}")
                self._app_chip_btn.show()
            else:
                self._app_chip_btn.hide()
        else:
            self._artist_lbl.set_text(friendly or snap.player_name)
            self._app_chip_btn.hide()

        self._paused_lbl.set_visible(not snap.playing)

        if snap.players > 1:
            n_dots = min(snap.players, PLAYER_DOTS_MAX)
            dots_w = int(n_dots * DOT_STEP + 10)
            self._dots_area.set_size_request(dots_w, 20)
            self._dots_area.show()
            self._dots_area.queue_draw()
        else:
            self._dots_area.hide()

        show_pin = self._lyrics_on and self._closed_lyrics_on
        if show_pin:
            self._pin_btn.set_label("Pinned" if self._pin_closed_lyrics else "Pin lyrics")
            ctx = self._pin_btn.get_style_context()
            if self._pin_closed_lyrics:
                ctx.remove_class("pq-music-chip")
                ctx.remove_class("pq-music-chip-btn")
                ctx.add_class("pq-music-pin-on")
            else:
                ctx.remove_class("pq-music-pin-on")
                ctx.add_class("pq-music-chip")
                ctx.add_class("pq-music-chip-btn")
            self._pin_btn.show()
        else:
            self._pin_btn.hide()

        self._update_volume_widgets()
        self._update_times_and_lyrics()
        self._art_area.queue_draw()
        self._controls_area.queue_draw()
        self._seek_area.queue_draw()

    def _update_volume_widgets(self) -> None:
        if self._widget is None:
            return
        if self._volume is None:
            self._vol_row.hide()
            return
        self._vol_row.show()
        level, muted = self._volume
        if muted or level <= 0.0:
            icon = "audio-volume-muted-symbolic"
        elif level < 0.34:
            icon = "audio-volume-low-symbolic"
        elif level < 0.67:
            icon = "audio-volume-medium-symbolic"
        else:
            icon = "audio-volume-high-symbolic"
        self._mute_icon.set_from_icon_name(icon, Gtk.IconSize.MENU)
        self._vol_area.queue_draw()

    def _update_times_and_lyrics(self) -> None:
        snap = self._snap
        if snap is None or self._widget is None:
            return
        now = _now_ms()
        key = (snap.title, snap.artist)
        last = (
            self._shown_pos[1]
            if (self._shown_pos is not None and self._shown_pos[0] == key)
            else None
        )
        pos = steady_position(last, estimate_position(snap, now), snap.playing)
        self._shown_pos = (key, pos)

        duration = snap.duration_ms
        if duration > 0:
            frac = self._seek_drag if self._seek_drag is not None else (pos / float(duration))
            shown = int(_clamp(frac, 0.0, 1.0) * duration)
            self._time_elapsed.set_text(fmt_time(shown))
            self._time_left.set_text(f"-{fmt_time(left_ms(duration, shown))}")
            self._time_hint.set_text("")
        else:
            self._time_elapsed.set_text(fmt_time(pos) if pos > 0 else "--:--")
            self._time_left.set_text("--:--")
            self._time_hint.set_text("Player doesn't report progress")

        lines = self._lines_for(key) if self._lyrics_on else None
        if self._lyrics_on and lines is not None:
            if not lines:
                self._lyric_cur.set_text(NO_LYRICS_TEXT)
                self._lyric_next.set_text("")
                self._lyric_next.hide()
                self._lyrics_box.show()
                return
            idx = current_line(lines, pos)
            if idx is not None:
                cur_text = lines[idx].text
                nxt_text = lines[idx + 1].text if (idx + 1 < len(lines)) else ""
                self._lyric_cur.set_text(cur_text)
                self._lyric_next.set_text(nxt_text)
                self._lyric_next.set_visible(bool(nxt_text))
                self._lyrics_box.show()
                return
        self._lyrics_box.hide()

    # --- Animation timer (only while open & playing/fading) ---

    def _needs_animation(self) -> bool:
        if not self._is_open or self._stopped:
            return False
        if self._snap is not None and self._snap.playing and self._snap.duration_ms > 0:
            return True
        if self._pressed is not None and (_now_ms() - self._pressed[1]) <= PRESS_MS:
            return True
        return False

    def _ensure_anim_timer(self) -> None:
        if self._needs_animation():
            if self._anim_timer is None:
                self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)
        else:
            self._stop_anim_timer()

    def _stop_anim_timer(self) -> None:
        if self._anim_timer is not None:
            GLib.source_remove(self._anim_timer)
            self._anim_timer = None

    def _on_anim_tick(self) -> bool:
        if not self._needs_animation():
            self._anim_timer = None
            if self._widget is not None:
                self._controls_area.queue_draw()
            return False
        self._update_times_and_lyrics()
        self._art_area.queue_draw()
        self._seek_area.queue_draw()
        if self._pressed is not None:
            self._controls_area.queue_draw()
            if (_now_ms() - self._pressed[1]) > PRESS_MS:
                self._pressed = None
        return True

    # --- Cairo drawing ---

    def _draw_art(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        theme = self._theme()
        accent = self._accent()
        playing = self._snap.playing if self._snap is not None else False
        phase = wave_phase(_now_ms()) if playing else None
        ax = ART_PAD_PX
        ay = max(0.0, (widget.get_allocated_height() - ART_PX) / 2.0)

        if phase is not None:
            cx = ax + ART_PX / 2.0
            cy = ay + ART_PX / 2.0
            grad = cairo.RadialGradient(cx, cy, ART_PX * 0.2, cx, cy, ART_PX * 0.62)
            grad.add_color_stop_rgba(
                0.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, GLOW_ALPHA / 255.0
            )
            grad.add_color_stop_rgba(1.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.0)
            cr.set_source(grad)
            cr.arc(cx, cy, ART_PX * 0.62, 0.0, math.tau)
            cr.fill()

        cr.save()
        _rounded_rect(cr, ax, ay, ART_PX, ART_PX, ART_RADIUS)
        if self._art_pixbuf is not None:
            cr.clip()
            pb_w = float(self._art_pixbuf.get_width())
            sx = ART_PX / pb_w
            cr.translate(ax, ay)
            cr.scale(sx, sx)
            Gdk.cairo_set_source_pixbuf(cr, self._art_pixbuf, 0.0, 0.0)
            cr.paint()
        else:
            _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14))
            cr.fill()
            # Simple music note icon placeholder
            _set_rgba(cr, theme.subtext)
            nx, ny = ax + ART_PX / 2.0, ay + ART_PX / 2.0
            cr.arc(nx - 6.0, ny + 9.0, 5.0, 0.0, math.tau)
            cr.fill()
            cr.arc(nx + 9.0, ny + 5.0, 5.0, 0.0, math.tau)
            cr.fill()
            cr.set_line_width(3.0)
            cr.move_to(nx - 2.0, ny + 9.0)
            cr.line_to(nx - 2.0, ny - 13.0)
            cr.line_to(nx + 13.0, ny - 17.0)
            cr.line_to(nx + 13.0, ny + 5.0)
            cr.stroke()
        cr.restore()

        if phase is None:
            _rounded_rect(cr, ax, ay, ART_PX, ART_PX, ART_RADIUS)
            _set_rgba(cr, Rgba(0, 0, 0, PAUSED_SHADE))
            cr.fill()

        # Corner equalizer badge
        rx, ry, rw, rh = ax + ART_PX - 22.0, ay + ART_PX - 22.0, 28.0, 28.0
        _rounded_rect(cr, rx, ry, rw, rh, 9.5)
        _set_rgba(cr, Rgba(theme.tint.r, theme.tint.g, theme.tint.b, 0xFF))
        cr.fill()

        bx, by, bw, bh = rx + 3.0, ry + 3.0, rw - 6.0, rh - 6.0
        _rounded_rect(cr, bx, by, bw, bh, 7.5)
        _set_rgba(cr, accent)
        cr.fill()

        ink = ink_on(accent)
        bar_w, gap, tall = 2.6, 2.4, bh * 0.56
        x0 = bx + (bw - 3.0 * bar_w - 2.0 * gap) / 2.0
        bottom = by + (bh + tall) / 2.0
        _set_rgba(cr, ink)
        for idx, frac in enumerate(eq_bars(phase)):
            bar_h = tall * frac
            _rounded_rect(cr, x0 + idx * (bar_w + gap), bottom - bar_h, bar_w, bar_h, bar_w / 2.0)
            cr.fill()
        return False

    def _draw_player_dots(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        snap = self._snap
        if snap is None or snap.players <= 1:
            return False
        theme = self._theme()
        accent = self._accent()
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        n = min(snap.players, PLAYER_DOTS_MAX)
        active = min(snap.player_index, n - 1)

        _rounded_rect(cr, 0.0, 1.0, w, h - 2.0, (h - 2.0) / 2.0)
        _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, 0x16))
        cr.fill()

        start_x = (w - (n - 1) * DOT_STEP) / 2.0
        cy = h / 2.0
        for i in range(n):
            radius = 3.2 if i == active else 2.4
            _set_rgba(cr, accent if i == active else theme.subtext)
            cr.arc(start_x + i * DOT_STEP, cy, radius, 0.0, math.tau)
            cr.fill()
        return False

    def _control_centers(self, width: float) -> tuple[float, float, float]:
        return (width - PREV_FROM_RIGHT, width - PLAY_FROM_RIGHT, width - NEXT_FROM_RIGHT)

    def _hit_control(self, x: float, y: float, width: float) -> Optional[MusicAction]:
        prev_x, play_x, next_x = self._control_centers(width)
        for cx, action, radius in (
            (prev_x, MusicAction.PREV, BUTTON_R),
            (play_x, MusicAction.PLAY_PAUSE, PLAY_LIGHT_R),
            (next_x, MusicAction.NEXT, BUTTON_R),
        ):
            if math.hypot(x - cx, y - CONTROLS_CY) <= radius:
                return action
        return None

    def _draw_soft_triangle(
        self,
        cr: cairo.Context,
        pts: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
    ) -> None:
        cr.move_to(pts[0][0], pts[0][1])
        cr.line_to(pts[1][0], pts[1][1])
        cr.line_to(pts[2][0], pts[2][1])
        cr.close_path()
        cr.fill_preserve()
        cr.set_line_width(2.4)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()

    def _draw_skip(
        self,
        cr: cairo.Context,
        cx: float,
        cy: float,
        size: float,
        direction: float,
        colour: Rgba,
    ) -> None:
        w = size * 0.5
        h = size * 0.62
        first = cx - direction * w * 5.0 / 6.0
        _set_rgba(cr, colour)
        for x0 in (first, first + direction * w):
            self._draw_soft_triangle(
                cr,
                ((x0, cy - h / 2.0), (x0 + direction * w, cy), (x0, cy + h / 2.0)),
            )

    def _draw_controls(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        theme = self._theme()
        accent = self._accent()
        playing = self._snap.playing if self._snap is not None else False
        w = float(widget.get_allocated_width())
        prev_x, play_x, next_x = self._control_centers(w)
        cy = CONTROLS_CY

        # Hover highlight ring
        if self._hover_control is not None:
            hx, hr = {
                MusicAction.PREV: (prev_x, BUTTON_R),
                MusicAction.PLAY_PAUSE: (play_x, PLAY_LIGHT_R),
                MusicAction.NEXT: (next_x, BUTTON_R),
            }[self._hover_control]
            _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1E))
            cr.arc(hx, cy, hr, 0.0, math.tau)
            cr.fill()

        # Fading click glow
        if self._pressed is not None:
            p_action, p_at = self._pressed
            strength = press_glow(_now_ms() - p_at)
            if strength is not None:
                px = {
                    MusicAction.PREV: prev_x,
                    MusicAction.PLAY_PAUSE: play_x,
                    MusicAction.NEXT: next_x,
                }.get(p_action)
                if px is not None:
                    grow = BUTTON_R * (0.9 + 0.35 * (1.0 - strength))
                    _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, int(strength * 64)))
                    cr.arc(px, cy, grow, 0.0, math.tau)
                    cr.fill()

        self._draw_skip(cr, prev_x, cy, 18.0, -1.0, theme.text)
        _set_rgba(cr, accent)
        cr.arc(play_x, cy, PLAY_R, 0.0, math.tau)
        cr.fill()

        ink = ink_on(accent)
        _set_rgba(cr, ink)
        if playing:
            bar_w = 18.0 * 0.3
            _rounded_rect(cr, play_x - 18.0 * 0.12 - bar_w, cy - 9.0, bar_w, 18.0, 2.5)
            cr.fill()
            _rounded_rect(cr, play_x + 18.0 * 0.12, cy - 9.0, bar_w, 18.0, 2.5)
            cr.fill()
        else:
            cx_play = play_x + 2.0
            self._draw_soft_triangle(
                cr,
                ((cx_play - 18.0 * 0.36, cy - 9.0), (cx_play + 9.0, cy), (cx_play - 18.0 * 0.36, cy + 9.0)),
            )

        self._draw_skip(cr, next_x, cy, 18.0, 1.0, theme.text)
        return False

    def _draw_seek_bar(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        snap = self._snap
        if snap is None:
            return False
        theme = self._theme()
        accent = self._accent()
        w = float(widget.get_allocated_width())
        cy = float(widget.get_allocated_height()) / 2.0
        x0, x1 = 3.0, max(3.0, w - 3.0)

        now = _now_ms()
        if self._seek_drag is not None:
            frac = self._seek_drag
        elif snap.duration_ms > 0:
            frac = estimate_position(snap, now) / float(snap.duration_ms)
        else:
            frac = 0.0
        frac = _clamp(frac, 0.0, 1.0)
        thumb = x0 + (x1 - x0) * frac

        cr.set_line_width(3.0)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        if thumb - 6.0 > x0:
            end_x = thumb - 6.0
            if snap.playing and snap.duration_ms > 0:
                ph = wave_phase(now)
                _set_rgba(cr, accent)
                step = 2.5
                x = x0
                cr.move_to(x, cy + math.sin((x - x0) / WAVE_LEN * math.tau + ph) * WAVE_AMP * min(1.0, (x - x0) / 10.0))
                while x < end_x:
                    x = min(end_x, x + step)
                    env = min(1.0, (x - x0) / 10.0, (end_x - x) / 10.0)
                    y = cy + math.sin((x - x0) / WAVE_LEN * math.tau - ph) * WAVE_AMP * max(0.0, env)
                    cr.line_to(x, y)
                cr.stroke()
            else:
                _set_rgba(cr, Rgba(accent.r, accent.g, accent.b, 0xA0))
                cr.move_to(x0, cy)
                cr.line_to(end_x, cy)
                cr.stroke()

        if thumb + 6.0 < x1:
            _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2E))
            cr.move_to(thumb + 6.0, cy)
            cr.line_to(x1, cy)
            cr.stroke()

        _rounded_rect(cr, thumb - 2.0, cy - 8.0, 4.0, 16.0, 2.0)
        _set_rgba(cr, theme.text)
        cr.fill()
        return False

    def _draw_volume_slider(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        if self._volume is None:
            return False
        theme = self._theme()
        accent = self._accent()
        level, muted = self._volume
        frac = _clamp(self._vol_drag if self._vol_drag is not None else level, 0.0, 1.0)

        w = float(widget.get_allocated_width())
        cy = float(widget.get_allocated_height()) / 2.0
        x0, x1 = 4.0, max(4.0, w - 6.0)
        fill_x = x0 + (x1 - x0) * frac

        _rounded_rect(cr, x0, cy - 2.0, x1 - x0, 4.0, 2.0)
        _set_rgba(cr, Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A))
        cr.fill()

        if fill_x > x0:
            _rounded_rect(cr, x0, cy - 2.0, fill_x - x0, 4.0, 2.0)
            _set_rgba(cr, theme.subtext if muted else accent)
            cr.fill()

        _set_rgba(cr, theme.text)
        cr.arc(fill_x, cy, 5.5, 0.0, math.tau)
        cr.fill()
        return False

    # --- User interaction ---

    def _on_controls_motion(self, widget: Gtk.DrawingArea, event: Gdk.EventMotion) -> bool:
        hit = self._hit_control(event.x, event.y, float(widget.get_allocated_width()))
        if hit != self._hover_control:
            self._hover_control = hit
            widget.queue_draw()
        return False

    def _on_controls_leave(self, widget: Gtk.DrawingArea, _event: Any) -> bool:
        if self._hover_control is not None:
            self._hover_control = None
            widget.queue_draw()
        return False

    def _on_controls_click(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        action = self._hit_control(event.x, event.y, float(widget.get_allocated_width()))
        if action is not None:
            self._trigger_music_action(action)
        return True

    def _trigger_music_action(self, action: MusicAction, seek_frac: float = 0.0) -> None:
        snap = self._snap
        if snap is None:
            return
        now = _now_ms()
        if action not in (MusicAction.SEEK, MusicAction.SWITCH):
            self._pressed = (action, now)

        if action is MusicAction.PLAY_PAUSE:
            est = estimate_position(snap, now)
            updated = replace(snap, position_ms=est, updated_at_ms=now, playing=not snap.playing)
            self._snap = updated
            self._shown_pos = None
            run_background(lambda: _send_player_action(snap.player_name, action))
        elif action in (MusicAction.NEXT, MusicAction.PREV):
            self._snap = replace(snap, position_ms=0, updated_at_ms=now)
            self._shown_pos = None
            run_background(lambda: _send_player_action(snap.player_name, action))
        elif action is MusicAction.SEEK:
            clamped = _clamp(seek_frac, 0.0, 1.0)
            target_ms = int(clamped * snap.duration_ms)
            self._snap = replace(snap, position_ms=target_ms, updated_at_ms=now)
            self._shown_pos = None
            run_background(
                lambda: _send_player_action(snap.player_name, action, clamped, snap.duration_ms)
            )
        elif action is MusicAction.SWITCH:
            with self._lock:
                self._cycle_index += 1
            self._wake_event.set()
            return

        self._refresh_ui()
        self._ensure_anim_timer()
        self._wake_event.set()

    def _seek_frac_from_event(self, widget: Gtk.DrawingArea, x: float) -> float:
        w = max(1.0, float(widget.get_allocated_width()) - 6.0)
        return _clamp((x - 3.0) / w, 0.0, 1.0)

    def _can_seek(self) -> bool:
        return self._snap is not None and self._snap.duration_ms > 0 and not self._snap.no_seek

    def _on_seek_press(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1 or not self._can_seek():
            return False
        self._seek_drag = self._seek_frac_from_event(widget, event.x)
        self._update_times_and_lyrics()
        widget.queue_draw()
        return True

    def _on_seek_motion(self, widget: Gtk.DrawingArea, event: Gdk.EventMotion) -> bool:
        if self._seek_drag is None:
            return False
        self._seek_drag = self._seek_frac_from_event(widget, event.x)
        self._update_times_and_lyrics()
        widget.queue_draw()
        return True

    def _on_seek_release(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1 or self._seek_drag is None:
            return False
        frac = self._seek_frac_from_event(widget, event.x)
        self._seek_drag = None
        self._trigger_music_action(MusicAction.SEEK, frac)
        return True

    def _vol_frac_from_event(self, widget: Gtk.DrawingArea, x: float) -> float:
        w = max(1.0, float(widget.get_allocated_width()) - 10.0)
        return _clamp((x - 4.0) / w, 0.0, 1.0)

    def _set_volume_level(self, level: float) -> None:
        clamped = _clamp(level, 0.0, 1.0)
        muted = self._volume[1] if self._volume is not None else False
        if clamped > 0.0:
            muted = False
        self._volume = (clamped, muted)
        sink_id = self._sink_input_id
        run_background(lambda: _apply_pactl_volume(clamped, sink_id))
        self._update_volume_widgets()

    def _on_vol_press(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1 or self._volume is None:
            return False
        self._vol_drag = self._vol_frac_from_event(widget, event.x)
        self._set_volume_level(self._vol_drag)
        return True

    def _on_vol_motion(self, widget: Gtk.DrawingArea, event: Gdk.EventMotion) -> bool:
        if self._vol_drag is None:
            return False
        self._vol_drag = self._vol_frac_from_event(widget, event.x)
        self._set_volume_level(self._vol_drag)
        return True

    def _on_vol_release(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1 or self._vol_drag is None:
            return False
        frac = self._vol_frac_from_event(widget, event.x)
        self._vol_drag = None
        self._set_volume_level(frac)
        return True

    def _on_vol_scroll(self, _widget: Gtk.DrawingArea, event: Gdk.EventScroll) -> bool:
        if self._volume is None:
            return False
        if event.direction == Gdk.ScrollDirection.UP:
            delta = 1.0
        elif event.direction == Gdk.ScrollDirection.DOWN:
            delta = -1.0
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if not ok or dy == 0.0:
                return False
            delta = -dy
        else:
            return False
        self._set_volume_level(step_volume(self._volume[0], delta))
        return True

    def _on_toggle_mute(self, _button: Gtk.Button) -> None:
        if self._volume is None:
            return
        level, muted = self._volume
        new_muted = not muted
        self._volume = (level, new_muted)
        sink_id = self._sink_input_id
        run_background(lambda: _apply_pactl_mute(new_muted, sink_id))
        self._update_volume_widgets()

    def _on_switch_player(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        self._trigger_music_action(MusicAction.SWITCH)
        return True

    def _on_open_player_clicked(self, _button: Gtk.Button) -> None:
        if self._snap is None:
            return
        player_name = self._snap.player_name
        run_background(lambda: _raise_player(player_name))
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _on_toggle_pin_lyrics(self, _button: Gtk.Button) -> None:
        new_state = not self._pin_closed_lyrics
        if _save_config_bool("music", "pin_closed_lyrics", new_state):
            self._pin_closed_lyrics = new_state
            if hasattr(self.app, "reload_config"):
                self.app.reload_config()
            self._refresh_ui()

    def _on_launch_app(self, _button: Gtk.Button, app_info: Gio.DesktopAppInfo) -> None:
        try:
            app_info.launch([], None)
        except GLib.Error as exc:
            logger.debug("could not launch %s: %s", app_info.get_name(), exc)
            return
        if hasattr(self.app, "collapse"):
            self.app.collapse()
