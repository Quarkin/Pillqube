"""Music panel: MPRIS playback, Cairo seek wave, per-app volume, synced lyrics, and closed live pill."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango, PangoCairo

import cairo

from pillqube.app import LiveInfo
from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba, Theme
from pillqube.core.constants import (
    APP_NAME,
    APP_VERSION,
    CONFIG_DIR,
    CONFIG_FILE,
    DATA_DIR,
    PanelId,
)
from pillqube.panels import lyrics as lyrics_mod
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Layout constants matching PixelPerch src/music/panel.rs
ART_SIZE = 88.0
ART_RADIUS = 16.0
ART_DECODE_PX = 192
CONTROLS_W = 156.0
PREV_FROM_RIGHT = 128.0
PLAY_FROM_RIGHT = 74.0
NEXT_FROM_RIGHT = 22.0
BUTTON_R = 22.0
PLAY_R = 23.0
PLAY_LIGHT_R = PLAY_R + 5.0
TEXT_GAP = 16.0
SEEK_GAP = 24.0
CHIP_H = 18.0
CHIP_PAD = 7.0
PIN_SPACE = 15.0
PLAYER_DOTS_MAX = 6
DOT_STEP = 10.0
CONTROLS_CY = 34.0
LYRIC_H = 44.0

# Animation & wave constants
FRAME_MS = 33
PRESS_MS = 260
WAVE_PERIOD_MS = 1400
WAVE_LEN = 17.0
WAVE_AMP = 3.2
WAVE_STEP_PX = 2.5
EQ_REST = 0.55
GLOW_ALPHA = 0x48
PAUSED_SHADE = 0x5C

# Timings & caches
POLL_OPEN_S = 1.0
POLL_CLOSED_S = 2.0
SETTLE_DELAY_S = 0.22
LOOK_AGAIN_MS = 1000
SEND_EVERY_MS = 33
MIN_LYRIC_DELAY_MS = 150
LYRICS_CACHE_MAX = 20
MAX_ART_BYTES = 5 * 1024 * 1024  # 5 MiB download cap
MAX_CACHED_ART_FILES = 10
ART_TIMEOUT_S = 6.0
VOLUME_WHEEL_STEP = 0.02
CMD_TIMEOUT_S = 2.0

ON_ACCENT = Rgba(0x10, 0x10, 0x12, 0xFF)
WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)

_SAFE_PLAYER_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_SAFE_SINK_ID_RE = re.compile(r"^\d+$")
_SAFE_DEVICE_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_FIELD_SEP = "\x1f"

_KNOWN_APPS: tuple[tuple[str, str], ...] = (
    ("spotify", "Spotify"),
    ("firefox", "Firefox"),
    ("chromium", "Chromium"),
    ("chrome", "Chrome"),
    ("brave", "Brave"),
    ("vivaldi", "Vivaldi"),
    ("opera", "Opera"),
    ("vlc", "VLC"),
    ("mpv", "MPV"),
    ("celluloid", "Celluloid"),
    ("rhythmbox", "Rhythmbox"),
    ("audacious", "Audacious"),
    ("strawberry", "Strawberry"),
    ("clementine", "Clementine"),
    ("elisa", "Elisa"),
    ("amberol", "Amberol"),
    ("lollypop", "Lollypop"),
    ("cmus", "cmus"),
    ("kdeconnect", "KDE Connect"),
    ("youtube", "YouTube"),
)

# (key, display name, desktop_id candidates, fallback HTTPS URL, monogram, RGB)
_LAUNCH_CANDIDATES: tuple[
    tuple[str, str, tuple[str, ...], Optional[str], str, tuple[float, float, float]],
    ...,
] = (
    ("spotify", "Spotify", ("spotify.desktop", "com.spotify.Client.desktop"), "https://open.spotify.com", "S", (0.11, 0.73, 0.33)),
    ("youtube", "YouTube Music", (), "https://music.youtube.com", "Y", (0.90, 0.14, 0.14)),
    ("vlc", "VLC", ("vlc.desktop", "org.videolan.VLC.desktop"), None, "V", (0.95, 0.45, 0.08)),
    ("rhythmbox", "Rhythmbox", ("rhythmbox.desktop", "org.gnome.Rhythmbox3.desktop"), None, "R", (0.28, 0.56, 0.88)),
    ("celluloid", "Celluloid", ("io.github.celluloid_player.Celluloid.desktop", "celluloid.desktop"), None, "C", (0.38, 0.42, 0.88)),
    ("audacious", "Audacious", ("audacious.desktop",), None, "A", (0.24, 0.62, 0.82)),
    ("strawberry", "Strawberry", ("org.strawberrymusicplayer.strawberry.desktop", "strawberry.desktop"), None, "St", (0.85, 0.25, 0.38)),
    ("firefox", "Firefox", ("firefox.desktop", "org.mozilla.firefox.desktop"), None, "F", (0.95, 0.42, 0.18)),
)

TrackKey = tuple[str, str]


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --- Geometry, state & pure helpers ---


@dataclass
class _RectF:
    x: float
    y: float
    w: float
    h: float

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px <= self.x + self.w and self.y <= py <= self.y + self.h

    def inset(self, amount: float) -> _RectF:
        return _RectF(
            self.x + amount,
            self.y + amount,
            max(0.0, self.w - 2.0 * amount),
            max(0.0, self.h - 2.0 * amount),
        )


@dataclass
class _HitRegion:
    rect: _RectF
    action: str
    payload: Any = None
    radius: float = 8.0
    drag: bool = False


@dataclass
class MediaSnapshot:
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
    no_seek: bool = False
    player: int = 0
    players: int = 1


@dataclass
class _AppVolume:
    key: str  # numeric sink-input ID
    name: str
    binary: str
    pids: list[int]
    level: float
    muted: bool
    active: bool


@dataclass
class _LastPlayed:
    title: str
    artist: str
    art: Optional[GdkPixbuf.Pixbuf] = None


@dataclass(frozen=True)
class _LaunchPlace:
    key: str
    name: str
    desktop_id: Optional[str]
    url: Optional[str]
    monogram: str
    rgb: tuple[float, float, float]


def estimate_position(snap: MediaSnapshot, now_ms: int) -> int:
    if not snap.playing:
        pos = max(0, int(snap.position_ms))
    else:
        elapsed = max(0, now_ms - snap.updated_at_ms)
        rate = snap.rate if (0.1 <= snap.rate <= 4.0) else 1.0
        pos = max(0, int(snap.position_ms + elapsed * rate))
    if snap.duration_ms > 0:
        return min(int(snap.duration_ms), pos)
    return pos


def steady_position(last_shown: Optional[int], estimated: int, playing: bool) -> int:
    """Keep displayed time steady against minor poll jitter while playing."""
    if not playing or last_shown is None:
        return estimated
    if estimated < last_shown and (last_shown - estimated) < 1200:
        return last_shown
    return estimated


def left_ms(duration_ms: int, shown_ms: int) -> int:
    return max(0, (duration_ms // 1000) - (shown_ms // 1000)) * 1000


def fmt_time(ms: int) -> str:
    total_s = max(0, int(ms)) // 1000
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def live_lyric(
    lines: list[lyrics_mod.LyricLine],
    pos_ms: int,
) -> tuple[Optional[str], Optional[int]]:
    """Return current non-empty synced lyric line and ms delay until next timestamp."""
    if not lines:
        return (None, None)
    idx = lyrics_mod.current_line(lines, pos_ms)
    if idx is not None:
        text = lines[idx].text.strip()
        lyric: Optional[str] = text if text else None
        search_from = idx + 1
    else:
        lyric = None
        search_from = 0

    next_ms: Optional[int] = None
    for nxt in lines[search_from:]:
        if nxt.at_ms > pos_ms:
            next_ms = max(MIN_LYRIC_DELAY_MS, int(nxt.at_ms - pos_ms))
            break
    return (lyric, next_ms)


def app_name(app_id: str) -> str:
    lower = app_id.lower()
    for needle, label in _KNOWN_APPS:
        if needle in lower:
            return label
    stem = app_id.split(".", 1)[0].strip()
    return stem[:1].upper() + stem[1:].lower() if stem else ""


def valid_player_id(player_id: str) -> bool:
    return (
        bool(player_id)
        and not player_id.startswith("-")
        and _SAFE_PLAYER_RE.fullmatch(player_id) is not None
    )


def ink_on(colour: Rgba) -> Rgba:
    lum = 0.299 * colour.r + 0.587 * colour.g + 0.114 * colour.b
    return ON_ACCENT if lum >= 140.0 else WHITE


def wave_phase(now_ms: int) -> float:
    return ((now_ms % WAVE_PERIOD_MS) / float(WAVE_PERIOD_MS)) * math.tau


def eq_bars(phase: Optional[float]) -> tuple[float, float, float]:
    if phase is None:
        return (EQ_REST, EQ_REST, EQ_REST)
    return (
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 1.0 + 0.0)),
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 2.0 + 1.9)),
        0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase * 3.0 + 4.1)),
    )


def press_glow(age_ms: int) -> Optional[float]:
    if age_ms < PRESS_MS:
        return 1.0 - (age_ms / float(PRESS_MS))
    return None


def skip_sides(cx: float, w: float, direction: float) -> tuple[float, float]:
    """Center the visual weight of two skip triangles on ``cx``."""
    first = cx - direction * w * 5.0 / 6.0
    return (first, first + direction * w)


def step_volume(current: float, delta: float) -> float:
    return _clamp(current + (delta / 120.0) * VOLUME_WHEEL_STEP, 0.0, 1.0)


def _row_boxes(area: _RectF, top: float) -> tuple[_RectF, _RectF, _RectF]:
    art = _RectF(area.x, top, ART_SIZE, ART_SIZE)
    ctl = _RectF(area.x + area.w - CONTROLS_W, top, CONTROLS_W, ART_SIZE)
    tx = art.x + ART_SIZE + 18.0
    first_btn = ctl.x + ctl.w - PREV_FROM_RIGHT - BUTTON_R
    text_w = max(40.0, first_btn - TEXT_GAP - tx)
    return (art, _RectF(tx, top, text_w, ART_SIZE), ctl)


def _player_dots_width(players: int) -> float:
    count = min(max(1, players), PLAYER_DOTS_MAX)
    return count * DOT_STEP + 2.0 * CHIP_PAD - 4.0


def _local_update(snap: MediaSnapshot, action: str, value: float, now_ms: int) -> None:
    if action == "play_pause":
        snap.position_ms = estimate_position(snap, now_ms)
        snap.updated_at_ms = now_ms
        snap.playing = not snap.playing
    elif action == "seek":
        frac = _clamp(value, 0.0, 1.0)
        snap.position_ms = int(frac * snap.duration_ms)
        snap.updated_at_ms = now_ms
    elif action in ("next", "prev"):
        snap.position_ms = 0
        snap.updated_at_ms = now_ms


# --- Subprocess helpers (MPRIS, pactl, window focus) ---


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = CMD_TIMEOUT_S) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_cmd_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return (False, "")
    return (proc.returncode == 0, proc.stdout)


def _list_mpris_players() -> list[str]:
    ok, out = _run_cmd(["playerctl", "-l"])
    if not ok:
        return []
    return [line.strip() for line in out.splitlines() if valid_player_id(line.strip())]


def _probe_can_seek(player: str) -> bool:
    """Query org.mpris.MediaPlayer2.Player.CanSeek via gdbus; default True on failure."""
    if not shutil.which("gdbus") or not valid_player_id(player):
        return True
    dest = f"org.mpris.MediaPlayer2.{player}"
    ok, out = _run_cmd(
        [
            "gdbus",
            "call",
            "--session",
            "--dest",
            dest,
            "--object-path",
            "/org/mpris/MediaPlayer2",
            "--method",
            "org.freedesktop.DBus.Properties.Get",
            "org.mpris.MediaPlayer2.Player",
            "CanSeek",
        ],
        timeout=0.8,
    )
    if not ok:
        return True
    return "false" not in out.lower()


def _probe_snapshot(
    preferred_player: Optional[str],
    can_seek_cache: dict[tuple[str, str, str], bool],
) -> tuple[Optional[MediaSnapshot], list[str]]:
    players = _list_mpris_players()
    if not players:
        return (None, [])

    chosen: Optional[str] = None
    if preferred_player and preferred_player in players:
        chosen = preferred_player
    else:
        # Prefer the first actively playing player, else the first available player.
        for candidate in players:
            ok_s, s_out = _run_cmd(["playerctl", "-p", candidate, "status"])
            if ok_s and s_out.strip().lower() == "playing":
                chosen = candidate
                break
        if chosen is None:
            chosen = players[0]

    ok_st, st_out = _run_cmd(["playerctl", "-p", chosen, "status"])
    if not ok_st:
        return (None, players)
    status_low = st_out.strip().lower()
    if status_low == "stopped":
        return (None, players)
    playing = status_low == "playing"

    fmt = _FIELD_SEP.join(
        (
            "{{title}}",
            "{{artist}}",
            "{{album}}",
            "{{mpris:length}}",
            "{{mpris:artUrl}}",
        )
    )
    ok_meta, meta_out = _run_cmd(["playerctl", "-p", chosen, "metadata", "--format", fmt])
    if not ok_meta:
        return (None, players)
    parts = meta_out.rstrip("\r\n").split(_FIELD_SEP)
    if len(parts) < 5:
        parts.extend([""] * (5 - len(parts)))
    title, artist, album, length_raw, art_url = (p.strip() for p in parts[:5])
    if not title and not artist:
        return (None, players)

    duration_ms = 0
    if length_raw.isdigit():
        duration_ms = int(length_raw) // 1000

    position_ms = 0
    ok_pos, pos_out = _run_cmd(["playerctl", "-p", chosen, "position"])
    if ok_pos and pos_out.strip():
        try:
            position_ms = max(0, int(round(float(pos_out.strip()) * 1000.0)))
        except ValueError:
            position_ms = 0

    seek_key = (chosen, title, artist)
    if seek_key not in can_seek_cache:
        if len(can_seek_cache) > 16:
            can_seek_cache.clear()
        can_seek_cache[seek_key] = _probe_can_seek(chosen)
    no_seek = not can_seek_cache[seek_key]

    snap = MediaSnapshot(
        app_id=chosen,
        title=title,
        artist=artist,
        album=album,
        playing=playing,
        position_ms=position_ms,
        duration_ms=duration_ms,
        updated_at_ms=_now_ms(),
        rate=1.0,
        art_url=art_url,
        no_seek=no_seek,
        player=players.index(chosen),
        players=len(players),
    )
    return (snap, players)


def _send_mpris_action(player: str, action: str, value: float = 0.0, duration_ms: int = 0) -> None:
    if not valid_player_id(player) or not shutil.which("playerctl"):
        return
    if action == "play_pause":
        _run_cmd(["playerctl", "-p", player, "play-pause"])
    elif action == "next":
        _run_cmd(["playerctl", "-p", player, "next"])
    elif action == "prev":
        _run_cmd(["playerctl", "-p", player, "previous"])
    elif action == "seek" and duration_ms > 0:
        target_s = _clamp(value, 0.0, 1.0) * (duration_ms / 1000.0)
        _run_cmd(["playerctl", "-p", player, "position", f"{target_s:.2f}"])


def _parent_pid(pid: int) -> Optional[int]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        right_paren = raw.rfind(")")
        if right_paren == -1:
            return None
        fields = raw[right_paren + 2 :].split()
        if len(fields) < 2:
            return None
        ppid = int(fields[1])
        return ppid if ppid > 1 else None
    except (OSError, ValueError):
        return None


def _descends_from(pid: int, roots: set[int]) -> bool:
    seen: set[int] = set()
    cur = _parent_pid(pid)
    for _ in range(4):
        if cur is None or cur in seen:
            return False
        if cur in roots:
            return True
        seen.add(cur)
        cur = _parent_pid(cur)
    return False


def _probe_audio_state() -> tuple[Optional[tuple[float, bool]], list[_AppVolume]]:
    if not shutil.which("pactl"):
        return (None, [])

    master: Optional[tuple[float, bool]] = None
    ok_v, v_out = _run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    ok_m, m_out = _run_cmd(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if ok_v:
        match = re.search(r"(\d+)%", v_out)
        if match:
            level = _clamp(int(match.group(1)) / 100.0, 0.0, 1.0)
            muted = ok_m and ("yes" in m_out.lower())
            master = (level, muted)

    apps: list[_AppVolume] = []
    ok_apps, apps_raw = _run_cmd(["pactl", "list", "sink-inputs"])
    if ok_apps:
        cur_id = ""
        cur_name = ""
        cur_bin = ""
        cur_pids: list[int] = []
        cur_level: Optional[float] = None
        cur_muted = False
        cur_corked = False

        def _flush() -> None:
            if cur_id and cur_level is not None:
                apps.append(
                    _AppVolume(
                        key=cur_id,
                        name=cur_name,
                        binary=cur_bin,
                        pids=list(cur_pids),
                        level=cur_level,
                        muted=cur_muted,
                        active=not cur_corked,
                    )
                )

        for raw_line in apps_raw.splitlines():
            stripped = raw_line.strip()
            m_id = re.match(r"^Sink Input #(\d+)$", stripped)
            if m_id:
                _flush()
                cur_id = m_id.group(1)
                cur_name = ""
                cur_bin = ""
                cur_pids = []
                cur_level = None
                cur_muted = False
                cur_corked = False
            elif not cur_id:
                continue
            elif stripped.startswith("Corked:"):
                cur_corked = "yes" in stripped.lower()
            elif stripped.startswith("Mute:"):
                cur_muted = "yes" in stripped.lower()
            elif stripped.startswith("Volume:"):
                m_pct = re.search(r"(\d+)%", stripped)
                if m_pct:
                    cur_level = _clamp(int(m_pct.group(1)) / 100.0, 0.0, 1.0)
            elif stripped.startswith("application.name ="):
                cur_name = stripped.split("=", 1)[1].strip().strip('"')
            elif stripped.startswith("application.process.binary ="):
                cur_bin = stripped.split("=", 1)[1].strip().strip('"')
            elif stripped.startswith("application.process.id ="):
                raw_pid = stripped.split("=", 1)[1].strip().strip('"')
                if raw_pid.isdigit():
                    cur_pids.append(int(raw_pid))
        _flush()

    return (master, apps)


def _match_player_audio(
    apps: list[_AppVolume],
    app_id: str,
    playing: bool,
    last_key: Optional[str],
) -> Optional[_AppVolume]:
    if not apps or not app_id:
        return None
    tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", app_id.lower())
        if len(tok) >= 3 and tok not in ("instance", "org", "com", "mpris", "mediaplayer2")
    }
    if not tokens:
        return None

    def _named(entry: _AppVolume) -> bool:
        hay = f"{entry.name} {Path(entry.binary).name if entry.binary else ''}".lower()
        return any(tok in hay for tok in tokens)

    named_rows = [a for a in apps if _named(a)]
    for row in named_rows:
        if row.active:
            return row

    # Check child/helper audio streams spawned by the player (e.g., Chromium/Electron helpers).
    if named_rows:
        root_pids = {pid for row in named_rows for pid in row.pids}
        if root_pids:
            for row in apps:
                if row in named_rows:
                    continue
                if (playing and row.active) or (last_key is not None and row.key == last_key):
                    if any(_descends_from(pid, root_pids) for pid in row.pids):
                        return row
        if not playing:
            return named_rows[0]

    return None


def _set_volume(volume_key: Optional[str], level: float) -> None:
    if not shutil.which("pactl"):
        return
    pct = max(0, min(100, round(_clamp(level, 0.0, 1.0) * 100)))
    if volume_key and _SAFE_SINK_ID_RE.fullmatch(volume_key):
        _run_cmd(["pactl", "set-sink-input-volume", volume_key, f"{pct}%"])
        if pct > 0:
            _run_cmd(["pactl", "set-sink-input-mute", volume_key, "0"])
    else:
        _run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"])
        if pct > 0:
            _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])


def _set_mute(volume_key: Optional[str], muted: bool) -> None:
    if not shutil.which("pactl"):
        return
    flag = "1" if muted else "0"
    if volume_key and _SAFE_SINK_ID_RE.fullmatch(volume_key):
        _run_cmd(["pactl", "set-sink-input-mute", volume_key, flag])
    else:
        _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", flag])


def _focus_player_window(app_id: str) -> None:
    needle = app_id.split(".", 1)[0].strip().lower()
    if not needle or not _SAFE_DEVICE_RE.fullmatch(needle):
        return
    my_pid = str(os.getpid())
    if shutil.which("wmctrl"):
        ok, out = _run_cmd(["wmctrl", "-lpx"], timeout=0.9)
        if ok:
            for line in out.splitlines():
                cols = line.split(None, 5)
                if len(cols) >= 4 and cols[2] != my_pid and needle in cols[3].lower():
                    _run_cmd(["wmctrl", "-ia", cols[0]], timeout=0.8)
                    return
    if shutil.which("xdotool"):
        ok, out = _run_cmd(["xdotool", "search", "--onlyvisible", "--class", needle], timeout=0.8)
        if ok:
            for wid in out.splitlines():
                wid = wid.strip()
                if not wid.isdigit():
                    continue
                ok_p, p_out = _run_cmd(["xdotool", "getwindowpid", wid], timeout=0.5)
                if ok_p and p_out.strip() == my_pid:
                    continue
                _run_cmd(["xdotool", "windowactivate", wid], timeout=0.8)
                return


# --- Album art resolution & accent extraction ---


def _art_cache_dir() -> Path:
    folder = DATA_DIR / "art"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _prune_art_cache() -> None:
    try:
        files = sorted(
            (p for p in _art_cache_dir().iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[MAX_CACHED_ART_FILES:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _resolve_art_path(art_url: str) -> Optional[str]:
    cleaned = art_url.strip()
    if not cleaned:
        return None
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            return None
        local = urllib.request.url2pathname(parsed.path)
        return local if (local and os.path.isfile(local)) else None

    if parsed.scheme == "https" or (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    ):
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
        dest = _art_cache_dir() / f"{digest}.img"
        if dest.is_file() and dest.stat().st_size > 0:
            return str(dest)
        req = urllib.request.Request(
            cleaned,
            headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=ART_TIMEOUT_S) as resp:
                raw = resp.read(MAX_ART_BYTES + 1)
            if not raw or len(raw) > MAX_ART_BYTES:
                return None
            kept.write_plain(dest, raw)
            _prune_art_cache()
            return str(dest)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.debug("album art download failed: %s", exc)
            return None
    return None


def _extract_art_accent(pixbuf: GdkPixbuf.Pixbuf) -> Optional[Rgba]:
    tiny = pixbuf.scale_simple(24, 24, GdkPixbuf.InterpType.BILINEAR)
    if tiny is None:
        return None
    pixels = tiny.get_pixels()
    stride = tiny.get_rowstride()
    n_ch = tiny.get_n_channels()
    w, h = tiny.get_width(), tiny.get_height()

    acc_r = acc_g = acc_b = acc_w = 0.0
    for y in range(h):
        row = y * stride
        for x in range(w):
            i = row + x * n_ch
            r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
            hi = max(r, g, b)
            lo = min(r, g, b)
            if hi >= 55 and lo <= 225:
                sat = (hi - lo) / float(hi)
                if sat >= 0.22:
                    wt = sat * sat
                    acc_r += r * wt
                    acc_g += g * wt
                    acc_b += b * wt
                    acc_w += wt

    if acc_w <= 0.0:
        return None
    return Rgba(
        max(0, min(255, round(acc_r / acc_w))),
        max(0, min(255, round(acc_g / acc_w))),
        max(0, min(255, round(acc_b / acc_w))),
        255,
    )


def _decode_art_and_accent(path_str: str) -> tuple[Optional[GdkPixbuf.Pixbuf], Optional[Rgba]]:
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            path_str, ART_DECODE_PX, ART_DECODE_PX, True
        )
    except GLib.Error:
        return (None, None)
    return (pb, _extract_art_accent(pb))


# --- Quick-launch players for empty state ---


def _discover_launch_places(preferred: str) -> list[_LaunchPlace]:
    installed_ids: dict[str, Gio.AppInfo] = {}
    try:
        for info in Gio.AppInfo.get_all():
            aid = (info.get_id() or "").lower()
            if aid:
                installed_ids[aid] = info
    except Exception:  # noqa: BLE001
        pass

    local_places: list[_LaunchPlace] = []
    web_places: list[_LaunchPlace] = []
    for key, name, candidates, url, mono, rgb in _LAUNCH_CANDIDATES:
        matched_id: Optional[str] = None
        for cand in candidates:
            if cand.lower() in installed_ids:
                matched_id = installed_ids[cand.lower()].get_id()
                break
        if matched_id is not None:
            local_places.append(_LaunchPlace(key, name, matched_id, None, mono, rgb))
        elif url is not None:
            web_places.append(_LaunchPlace(key, name, None, url, mono, rgb))

    combined = [*local_places, *web_places]
    pref = preferred.strip().lower()
    if pref:
        combined.sort(key=lambda p: (0 if (pref in p.key or pref in p.name.lower()) else 1))
    return combined[:6]


def _load_desktop_icon(desktop_id: str, size_px: int) -> Optional[GdkPixbuf.Pixbuf]:
    try:
        info = Gio.DesktopAppInfo.new(desktop_id)
        if info is None or info.get_icon() is None:
            return None
        icon_theme = Gtk.IconTheme.get_default()
        if icon_theme is None:
            return None
        icon_info = icon_theme.lookup_by_gicon(
            info.get_icon(), size_px, Gtk.IconLookupFlags.FORCE_SIZE
        )
        return icon_info.load_icon() if icon_info is not None else None
    except (TypeError, GLib.Error):
        return None


# --- Comment-preserving TOML saver for [music] pin_closed_lyrics ---


def _save_music_bool(key: str, value: bool) -> bool:
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for music.%s: %s", key, exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    val_toml = "true" if value else "false"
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
            if current_section == "music" and not replaced:
                out.append(f"{key} = {val_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "music":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "music" and not replaced:
            km = key_re.match(line)
            if km:
                comment = f" {km.group(3)}" if km.group(3) else ""
                out.append(f"{km.group(1)}{val_toml}{comment}{ending}")
                replaced = True
                continue

        out.append(raw_line)

    if current_section == "music" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"{key} = {val_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[music]{newline}{key} = {val_toml}{newline}")

    updated = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid music.%s config update: %s", key, exc)
        return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not save music.%s: %s", key, exc)
        return False


# --- Cairo + PangoCairo drawing primitives ---


def _set_rgba(cr: cairo.Context, c: Rgba, alpha_override: Optional[float] = None) -> None:
    a = (c.a / 255.0) if alpha_override is None else alpha_override
    cr.set_source_rgba(c.r / 255.0, c.g / 255.0, c.b / 255.0, a)


def _round_rect(cr: cairo.Context, r: _RectF, radius: float) -> None:
    if r.w <= 0.0 or r.h <= 0.0:
        return
    rad = max(0.0, min(radius, r.w / 2.0, r.h / 2.0))
    cr.new_sub_path()
    cr.arc(r.x + r.w - rad, r.y + rad, rad, -math.pi / 2.0, 0.0)
    cr.arc(r.x + r.w - rad, r.y + r.h - rad, rad, 0.0, math.pi / 2.0)
    cr.arc(r.x + rad, r.y + r.h - rad, rad, math.pi / 2.0, math.pi)
    cr.arc(r.x + rad, r.y + rad, rad, math.pi, 1.5 * math.pi)
    cr.close_path()


def _soft_poly(cr: cairo.Context, pts: list[tuple[float, float]], colour: Rgba) -> None:
    if len(pts) < 3:
        return
    cr.save()
    cr.new_path()
    cr.move_to(*pts[0])
    for pt in pts[1:]:
        cr.line_to(*pt)
    cr.close_path()
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_width(2.5)
    _set_rgba(cr, colour)
    cr.fill_preserve()
    cr.stroke()
    cr.restore()


def _draw_play_glyph(cr: cairo.Context, cx: float, cy: float, s: float, c: Rgba) -> None:
    _soft_poly(
        cr,
        [(cx - s * 0.36, cy - s * 0.5), (cx + s * 0.5, cy), (cx - s * 0.36, cy + s * 0.5)],
        c,
    )


def _draw_pause_glyph(cr: cairo.Context, cx: float, cy: float, s: float, c: Rgba) -> None:
    w = s * 0.3
    _set_rgba(cr, c)
    for x in (cx - s * 0.12 - w, cx + s * 0.12):
        _round_rect(cr, _RectF(x, cy - s * 0.5, w, s), 2.5)
        cr.fill()


def _draw_skip_glyph(
    cr: cairo.Context, cx: float, cy: float, s: float, direction: float, c: Rgba
) -> None:
    w = s * 0.5
    h = s * 0.62
    for x0 in skip_sides(cx, w, direction):
        _soft_poly(
            cr,
            [(x0, cy - h / 2.0), (x0 + direction * w, cy), (x0, cy + h / 2.0)],
            c,
        )


def _draw_speaker_glyph(
    cr: cairo.Context, cx: float, cy: float, level: float, muted: bool, c: Rgba
) -> None:
    cr.save()
    _set_rgba(cr, c)
    # Speaker cone
    cr.new_path()
    cr.move_to(cx - 6.0, cy - 2.3)
    cr.line_to(cx - 3.3, cy - 2.3)
    cr.line_to(cx - 0.5, cy - 5.0)
    cr.line_to(cx - 0.5, cy + 5.0)
    cr.line_to(cx - 3.3, cy + 2.3)
    cr.line_to(cx - 6.0, cy + 2.3)
    cr.close_path()
    cr.fill()
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_width(1.5)
    if muted or level <= 0.0:
        cr.move_to(cx + 2.2, cy - 2.8)
        cr.line_to(cx + 6.5, cy + 2.8)
        cr.move_to(cx + 6.5, cy - 2.8)
        cr.line_to(cx + 2.2, cy + 2.8)
        cr.stroke()
    else:
        cr.arc(cx - 0.2, cy, 3.3, -0.75, 0.75)
        cr.stroke()
        if level >= 0.45:
            cr.new_sub_path()
            cr.arc(cx - 0.2, cy, 6.0, -0.75, 0.75)
            cr.stroke()
    cr.restore()


def _draw_pin_glyph(cr: cairo.Context, cx: float, cy: float, c: Rgba) -> None:
    cr.save()
    _set_rgba(cr, c)
    cr.translate(cx, cy)
    cr.rotate(math.pi / 5.0)
    _round_rect(cr, _RectF(-2.5, -4.5, 5.0, 2.2), 1.0)
    cr.fill()
    cr.rectangle(-1.4, -2.5, 2.8, 3.2)
    cr.fill()
    _round_rect(cr, _RectF(-3.0, 0.5, 6.0, 1.8), 0.9)
    cr.fill()
    cr.set_line_width(1.2)
    cr.move_to(0.0, 2.2)
    cr.line_to(0.0, 5.2)
    cr.stroke()
    cr.restore()


def _measure_text(
    cr: cairo.Context,
    text: str,
    *,
    size: float,
    weight: int = 400,
    mono: bool = False,
) -> float:
    if not text:
        return 0.0
    layout = PangoCairo.create_layout(cr)
    desc = Pango.FontDescription()
    desc.set_family("Monospace" if mono else "Sans")
    desc.set_absolute_size(size * Pango.SCALE)
    desc.set_weight(
        Pango.Weight.BOLD
        if weight >= 700
        else (Pango.Weight.SEMIBOLD if weight >= 600 else Pango.Weight.NORMAL)
    )
    layout.set_font_description(desc)
    layout.set_text(text, -1)
    _ink, logical = layout.get_pixel_extents()
    return float(logical.width)


def _draw_text(
    cr: cairo.Context,
    text: str,
    r: _RectF,
    *,
    size: float,
    color: Rgba,
    weight: int = 400,
    align: str = "left",
    mono: bool = False,
) -> float:
    if not text or r.w <= 1.0 or r.h <= 1.0:
        return 0.0
    layout = PangoCairo.create_layout(cr)
    desc = Pango.FontDescription()
    desc.set_family("Monospace" if mono else "Sans")
    desc.set_absolute_size(size * Pango.SCALE)
    desc.set_weight(
        Pango.Weight.BOLD
        if weight >= 700
        else (Pango.Weight.SEMIBOLD if weight >= 600 else Pango.Weight.NORMAL)
    )
    layout.set_font_description(desc)
    layout.set_text(text, -1)
    layout.set_single_paragraph_mode(True)
    layout.set_ellipsize(Pango.EllipsizeMode.END)
    layout.set_width(max(1, int(r.w * Pango.SCALE)))
    p_align = (
        Pango.Alignment.CENTER
        if align == "center"
        else (Pango.Alignment.RIGHT if align == "right" else Pango.Alignment.LEFT)
    )
    layout.set_alignment(p_align)
    _ink, logical = layout.get_pixel_extents()
    ty = r.y + (r.h - logical.height) / 2.0
    cr.save()
    _set_rgba(cr, color)
    cr.move_to(r.x, ty)
    PangoCairo.show_layout(cr, layout)
    cr.restore()
    return float(logical.width)


# --- Music Panel ---


class MusicPanel(BasePanel):
    """GTK 3 Music tab with MPRIS playback, Cairo seek wave, lyrics, and closed live pill."""

    panel_id = PanelId.MUSIC

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._canvas: Optional[Gtk.DrawingArea] = None
        self._stopped = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()

        # Config mirror
        self._lyrics_on = False
        self._closed_lyrics_on = False
        self._pin_closed_lyrics = False
        self._preferred_player = ""
        self._icons_only = False
        self._sync_cfg()

        # Media session state
        self._snap: Optional[MediaSnapshot] = None
        self._players: list[str] = []
        self._selected_player: Optional[str] = None
        self._can_seek_cache: dict[tuple[str, str, str], bool] = {}

        # Album art & accent
        self._art_url_loaded = ""
        self._art_path: Optional[str] = None
        self._art: Optional[GdkPixbuf.Pixbuf] = None
        self._art_accent: Optional[Rgba] = None

        # Audio / per-app volume state
        self._volume: Optional[tuple[float, bool]] = None
        self._volume_key: Optional[str] = None
        self._unheard = False
        self._vol_looked_ms = 0
        self._volume_bar: Optional[_RectF] = None
        self._over_volume = False
        self._last_vol_send_ms: Optional[int] = None

        # Lyrics cache & one-shot closed timer
        self._lyrics: deque[tuple[TrackKey, list[lyrics_mod.LyricLine]]] = deque(
            maxlen=LYRICS_CACHE_MAX
        )
        self._lyrics_pending: Optional[TrackKey] = None
        self._lyric_timer: Optional[int] = None
        self._last_live_sig: Optional[tuple[Any, ...]] = None

        # Interaction & animation state
        self._hits: list[_HitRegion] = []
        self._hover_idx: Optional[int] = None
        self._drag_seek: Optional[float] = None
        self._drag_vol: Optional[float] = None
        self._seek_rect: Optional[_RectF] = None
        self._pressed: Optional[tuple[str, int]] = None
        self._shown_pos: Optional[tuple[TrackKey, int]] = None
        self._anim_timer: Optional[int] = None

        # Empty-state cache
        self._last_played: Optional[_LastPlayed] = None
        self._places: list[_LaunchPlace] = []
        self._place_icons: dict[str, Optional[GdkPixbuf.Pixbuf]] = {}
        self._places_loaded = False

        # Start lightweight background MPRIS watcher so closed pill works immediately
        self._poll_thread: Optional[threading.Thread] = None
        if shutil.which("playerctl"):
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                name="pillqube-music",
                daemon=True,
            )
            self._poll_thread.start()

    def _theme(self) -> Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else Theme()

    def _sync_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        self._lyrics_on = bool(cfg.music.lyrics)
        self._closed_lyrics_on = bool(cfg.music.closed_lyrics)
        self._pin_closed_lyrics = bool(cfg.music.pin_closed_lyrics)
        self._preferred_player = str(cfg.music.player or "")
        self._icons_only = bool(cfg.music.icons_only)

    def _accent(self) -> Rgba:
        return self._art_accent if self._art_accent is not None else self._theme().accent

    # --- UI construction ---

    def build(self) -> Gtk.Widget:
        canvas = Gtk.DrawingArea()
        canvas.set_hexpand(True)
        canvas.set_vexpand(True)
        canvas.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
        )
        canvas.connect("draw", self._on_draw)
        canvas.connect("button-press-event", self._on_button_press)
        canvas.connect("motion-notify-event", self._on_motion)
        canvas.connect("button-release-event", self._on_button_release)
        canvas.connect("leave-notify-event", self._on_leave)
        canvas.connect("scroll-event", self._on_scroll)
        canvas.connect("grab-broken-event", self._on_grab_broken)
        self._canvas = canvas
        return canvas

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._sync_cfg()
        self._cancel_lyric_timer()
        self._maybe_fetch_lyrics()
        if self._snap is None:
            self._ensure_places()
        self._wake_event.set()
        self._ensure_anim_timer()
        self._redraw()

    def on_close(self) -> None:
        super().on_close()
        self._stop_anim_timer()
        self._drag_seek = None
        self._drag_vol = None
        self._over_volume = False
        self._volume_bar = None
        self._hover_idx = None
        self._schedule_lyric_timer()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_cfg()
            self._places_loaded = False
            self._last_live_sig = None
            if self._snap is None and self._is_open:
                self._ensure_places()
            self._maybe_fetch_lyrics()
            self._emit_live()
            self._schedule_lyric_timer()
            self._redraw()

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_event.set()
        self._wake_event.set()
        self._stop_anim_timer()
        self._cancel_lyric_timer()
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=0.4)
        self._poll_thread = None
        super().shutdown()

    # --- Background MPRIS & volume polling ---

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                pref = self._selected_player
                is_open = self._is_open
            snap, players = _probe_snapshot(pref, self._can_seek_cache)

            vol_result: Optional[tuple[Optional[tuple[float, bool]], list[_AppVolume]]] = None
            if snap is not None and (is_open or self._volume is None or self._unheard):
                vol_result = _probe_audio_state()

            if self._stop_event.is_set():
                return

            GLib.idle_add(self._apply_poll, snap, players, vol_result)
            wait_s = POLL_OPEN_S if is_open else POLL_CLOSED_S
            self._wake_event.wait(timeout=wait_s)
            self._wake_event.clear()

    def _apply_poll(
        self,
        snap: Optional[MediaSnapshot],
        players: list[str],
        vol_result: Optional[tuple[Optional[tuple[float, bool]], list[_AppVolume]]],
    ) -> bool:
        if self._stopped:
            return False

        self._players = players
        if snap is not None:
            self._selected_player = snap.app_id
        elif self._selected_player and self._selected_player not in players:
            self._selected_player = None

        prev = self._snap
        if prev is not None and snap is None:
            self._last_played = _LastPlayed(
                title=prev.title, artist=prev.artist, art=self._art
            )
            if self._is_open:
                self._ensure_places()

        self._snap = snap
        if snap is None:
            self._shown_pos = None
            self._art_url_loaded = ""
            self._art_path = None
            self._art = None
            self._art_accent = None
            self._volume_key = None
            self._unheard = False
        else:
            if prev is None or (prev.title, prev.artist) != (snap.title, snap.artist):
                self._shown_pos = None
            self._sync_art(snap.art_url)
            self._maybe_fetch_lyrics()
            if vol_result is not None:
                self._apply_audio_probe(vol_result, snap)

        self._emit_live()
        if self._is_open:
            self._ensure_anim_timer()
            self._redraw()
        else:
            self._schedule_lyric_timer()
        return False

    def _apply_audio_probe(
        self,
        vol_result: tuple[Optional[tuple[float, bool]], list[_AppVolume]],
        snap: MediaSnapshot,
    ) -> None:
        master, apps = vol_result
        self._vol_looked_ms = _now_ms()
        matched = _match_player_audio(apps, snap.app_id, snap.playing, self._volume_key)
        if matched is not None:
            if self._drag_vol is None:
                self._volume = (matched.level, matched.muted)
            self._volume_key = matched.key
            self._unheard = snap.playing and not matched.active
        else:
            if self._drag_vol is None:
                self._volume = master
            self._volume_key = None
            self._unheard = snap.playing

    def _look_volume_again(self) -> None:
        if self._unheard and (_now_ms() - self._vol_looked_ms) >= LOOK_AGAIN_MS:
            self._vol_looked_ms = _now_ms()
            self._wake_event.set()

    # --- Art & lyrics ---

    def _sync_art(self, art_url: str) -> None:
        if art_url == self._art_url_loaded:
            return
        self._art_url_loaded = art_url
        if not art_url:
            self._art_path = None
            self._art = None
            self._art_accent = None
            return

        expected_url = art_url

        def _work() -> tuple[Optional[str], Optional[GdkPixbuf.Pixbuf], Optional[Rgba]]:
            local = _resolve_art_path(expected_url)
            if local is None:
                return (None, None, None)
            pb, acc = _decode_art_and_accent(local)
            return (local, pb, acc)

        def _done(res: Any, err: Optional[Exception]) -> None:
            if self._stopped or expected_url != self._art_url_loaded:
                return
            if err is not None or not isinstance(res, tuple):
                self._art_path = None
                self._art = None
                self._art_accent = None
            else:
                self._art_path, self._art, self._art_accent = res
            self._emit_live()
            self._redraw()

        run_background(_work, _done)

    def _lines_for(self, key: TrackKey) -> Optional[list[lyrics_mod.LyricLine]]:
        for cached_key, lines in self._lyrics:
            if cached_key == key:
                return lines
        return None

    def _maybe_fetch_lyrics(self) -> None:
        snap = self._snap
        if not self._lyrics_on or snap is None or not snap.title:
            return
        key: TrackKey = (snap.title, snap.artist)
        if self._lines_for(key) is not None or self._lyrics_pending == key:
            return
        self._lyrics_pending = key
        query = lyrics_mod.TrackQuery(
            key=key,
            album=snap.album,
            duration_ms=snap.duration_ms,
        )
        lyrics_mod.fetch(query, lambda lines, k=key: self._on_lyrics_ready(k, lines))

    def _on_lyrics_ready(
        self,
        key: TrackKey,
        lines: list[lyrics_mod.LyricLine],
    ) -> None:
        if self._stopped:
            return
        if self._lyrics_pending == key:
            self._lyrics_pending = None
        if self._lines_for(key) is None:
            self._lyrics.append((key, list(lines)))
        self._emit_live()
        if not self._is_open:
            self._schedule_lyric_timer()
        else:
            self._redraw()

    def _lyric_pair(
        self,
        snap: MediaSnapshot,
        pos_ms: int,
    ) -> Optional[tuple[str, str]]:
        if not self._lyrics_on:
            return None
        lines = self._lines_for((snap.title, snap.artist))
        if not lines:
            return None
        idx = lyrics_mod.current_line(lines, pos_ms)
        if idx is None:
            return None
        nxt = lines[idx + 1].text if (idx + 1) < len(lines) else ""
        return (lines[idx].text, nxt)

    def _emit_live(self) -> None:
        emit = getattr(self.app, "emit_event", None)
        if not callable(emit):
            return
        snap = self._snap
        if snap is None or not snap.playing:
            if self._last_live_sig is not None:
                self._last_live_sig = None
                emit("live_info", None)
            return

        lines = (
            self._lines_for((snap.title, snap.artist))
            if (self._lyrics_on and self._closed_lyrics_on)
            else None
        )
        pos_ms = estimate_position(snap, _now_ms())
        lyric_text, next_ms = (
            live_lyric(lines, pos_ms) if lines is not None else (None, None)
        )
        has_lyrics = bool(lines)
        colour = self._art_accent if self._art_accent is not None else WHITE
        sig = (
            True,
            snap.title,
            snap.artist,
            self._art_path,
            lyric_text,
            has_lyrics,
            colour,
        )
        if sig == self._last_live_sig:
            return
        self._last_live_sig = sig
        emit(
            "live_info",
            LiveInfo(
                title=snap.title,
                artist=snap.artist,
                playing=True,
                color=colour,
                art_path=self._art_path,
                has_lyrics=has_lyrics,
                lyric=lyric_text,
                next_lyric_ms=next_ms,
            ),
        )

    def _cancel_lyric_timer(self) -> None:
        if self._lyric_timer is not None:
            GLib.source_remove(self._lyric_timer)
            self._lyric_timer = None

    def _schedule_lyric_timer(self) -> None:
        self._cancel_lyric_timer()
        if (
            self._stopped
            or self._is_open
            or not self._lyrics_on
            or not self._closed_lyrics_on
        ):
            return
        snap = self._snap
        if snap is None or not snap.playing:
            return
        lines = self._lines_for((snap.title, snap.artist))
        if not lines:
            return
        _lyric, next_ms = live_lyric(lines, estimate_position(snap, _now_ms()))
        if next_ms is not None:
            self._lyric_timer = GLib.timeout_add(next_ms, self._on_lyric_tick)

    def _on_lyric_tick(self) -> bool:
        self._lyric_timer = None
        if self._stopped or self._is_open:
            return False
        self._emit_live()
        self._schedule_lyric_timer()
        return False

    # --- Empty-state launch places ---

    def _ensure_places(self) -> None:
        if self._places_loaded:
            return
        self._places_loaded = True

        def _done(places: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None:
                return
            self._places = list(places)
            for place in self._places:
                if place.desktop_id and place.key not in self._place_icons:
                    self._place_icons[place.key] = _load_desktop_icon(place.desktop_id, 48)
            self._redraw()

        pref = self._preferred_player
        run_background(lambda p=pref: _discover_launch_places(p), _done)

    # --- Animation timer (runs strictly while open and animating) ---

    def _needs_frames(self) -> bool:
        if not self._is_open or self._stopped:
            return False
        moving = self._snap is not None and self._snap.playing and self._snap.duration_ms > 0
        fading = (
            self._pressed is not None
            and (_now_ms() - self._pressed[1]) <= PRESS_MS
        )
        return moving or fading

    def _ensure_anim_timer(self) -> None:
        if self._anim_timer is None and self._needs_frames():
            self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _stop_anim_timer(self) -> None:
        if self._anim_timer is not None:
            GLib.source_remove(self._anim_timer)
            self._anim_timer = None

    def _on_anim_tick(self) -> bool:
        if not self._needs_frames():
            self._anim_timer = None
            return False
        self._redraw()
        return True

    def _redraw(self) -> None:
        if self._canvas is not None and self._is_open:
            self._canvas.queue_draw()

    # --- Actions ---

    def _trigger_music_action(self, action: str, value: float = 0.0) -> None:
        snap = self._snap
        if snap is None:
            return
        if action == "switch":
            if len(self._players) > 1:
                cur_idx = (
                    self._players.index(snap.app_id)
                    if snap.app_id in self._players
                    else 0
                )
                nxt = self._players[(cur_idx + 1) % len(self._players)]
                with self._lock:
                    self._selected_player = nxt
                self._shown_pos = None
                self._wake_event.set()
            return

        now = _now_ms()
        if action != "seek":
            self._pressed = (action, now)
        player = snap.app_id
        duration = snap.duration_ms
        _local_update(snap, action, value, now)
        self._shown_pos = None
        self._emit_live()
        self._ensure_anim_timer()
        self._redraw()

        def _work() -> None:
            _send_mpris_action(player, action, value=value, duration_ms=duration)
            time.sleep(SETTLE_DELAY_S)

        run_background(_work, lambda _r, _e: self._wake_event.set())

    def _apply_volume(self, level: float, *, force: bool = False) -> None:
        clamped = _clamp(level, 0.0, 1.0)
        if self._volume is not None:
            _, muted = self._volume
            self._volume = (clamped, muted and clamped <= 0.0)
        else:
            self._volume = (clamped, False)
        self._look_volume_again()

        now = _now_ms()
        if force or self._last_vol_send_ms is None or (now - self._last_vol_send_ms) >= SEND_EVERY_MS:
            self._last_vol_send_ms = None if force else now
            key = self._volume_key
            run_background(lambda k=key, v=clamped: _set_volume(k, v))
        self._redraw()

    def _toggle_mute(self) -> None:
        if self._volume is None:
            return
        level, muted = self._volume
        nxt = not muted
        self._volume = (level, nxt)
        key = self._volume_key
        run_background(lambda k=key, m=nxt: _set_mute(k, m))
        self._redraw()

    def _toggle_pin_lyrics(self) -> None:
        nxt = not self._pin_closed_lyrics
        if _save_music_bool("pin_closed_lyrics", nxt):
            self._pin_closed_lyrics = nxt
            if hasattr(self.app, "reload_config"):
                self.app.reload_config()
            self._redraw()

    def _open_player_window(self) -> None:
        snap = self._snap
        if snap is None or not snap.app_id:
            return
        aid = snap.app_id
        run_background(lambda a=aid: _focus_player_window(a))
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _launch_place(self, place: _LaunchPlace) -> None:
        if place.desktop_id:
            try:
                info = Gio.DesktopAppInfo.new(place.desktop_id)
                if info is not None:
                    info.launch([], None)
            except (TypeError, GLib.Error) as exc:
                logger.debug("could not launch %s: %s", place.desktop_id, exc)
        elif place.url:
            try:
                Gio.AppInfo.launch_default_for_uri(place.url, None)
            except GLib.Error as exc:
                logger.debug("could not open %s: %s", place.url, exc)
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    # --- Drawing ---

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        if aw <= 4.0 or ah <= 4.0:
            return False

        self._hits.clear()
        self._seek_rect = None
        self._volume_bar = None
        area = _RectF(0.0, 0.0, aw, ah)
        theme = self._theme()

        snap = self._snap
        if snap is None:
            self._draw_empty(cr, area, theme)
            return False

        accent = self._accent()
        now = _now_ms()
        key: TrackKey = (snap.title, snap.artist)
        last = (
            self._shown_pos[1]
            if (self._shown_pos is not None and self._shown_pos[0] == key)
            else None
        )
        pos_ms = steady_position(last, estimate_position(snap, now), snap.playing)
        self._shown_pos = (key, pos_ms)

        lyric_pair = self._lyric_pair(snap, pos_ms)
        lines_entry = self._lines_for(key)
        no_lyrics_note = (
            "No lyrics for this track"
            if (self._lyrics_on and lines_entry is not None and not lines_entry)
            else None
        )

        block_h = ART_SIZE + SEEK_GAP + 26.0 + (LYRIC_H if (lyric_pair or no_lyrics_note) else 0.0)
        top = max(area.y, math.floor(area.y + (area.h - block_h) / 2.0))
        art_r, text_r, ctl_r = _row_boxes(area, top)
        phase = wave_phase(now) if snap.playing else None

        self._draw_art(cr, art_r, accent, theme, phase)
        pin_state = (
            self._pin_closed_lyrics
            if (self._lyrics_on and self._closed_lyrics_on)
            else None
        )
        self._draw_titles(cr, text_r, snap, accent, theme, pin_state)

        glow: Optional[tuple[str, float]] = None
        if self._pressed is not None:
            strength = press_glow(now - self._pressed[1])
            if strength is not None:
                glow = (self._pressed[0], strength)
        self._draw_controls(cr, ctl_r, snap.playing, accent, theme, glow)
        self._draw_volume(cr, ctl_r, accent, theme)

        # Seek bar + elapsed / remaining timestamps
        duration = snap.duration_ms
        if self._drag_seek is not None:
            frac = self._drag_seek
        elif duration > 0:
            frac = _clamp(pos_ms / float(duration), 0.0, 1.0)
        else:
            frac = 0.0

        seek_y = art_r.y + ART_SIZE + SEEK_GAP
        self._draw_seek(cr, area.x, area.w, seek_y, frac, phase, accent, theme)
        if duration > 0 and not snap.no_seek:
            seek_hit = _RectF(area.x, seek_y - 12.0, area.w, 24.0)
            self._seek_rect = seek_hit
            self._hits.append(_HitRegion(seek_hit, "seek", radius=6.0, drag=True))

        times_r = _RectF(area.x, seek_y + 9.0, area.w, 18.0)
        if duration > 0:
            shown_ms = int(frac * duration)
            _draw_text(
                cr,
                fmt_time(shown_ms),
                times_r,
                size=12.0,
                weight=600,
                color=theme.subtext,
                mono=True,
            )
            _draw_text(
                cr,
                f"-{fmt_time(left_ms(duration, shown_ms))}",
                times_r,
                size=12.0,
                weight=600,
                color=theme.subtext,
                align="right",
                mono=True,
            )
        else:
            _draw_text(
                cr,
                fmt_time(pos_ms) if pos_ms > 0 else "--:--",
                times_r,
                size=12.0,
                weight=600,
                color=theme.subtext,
                mono=True,
            )
            _draw_text(
                cr,
                "--:--",
                times_r,
                size=12.0,
                weight=600,
                color=theme.subtext,
                align="right",
                mono=True,
            )
            _draw_text(
                cr,
                "Player doesn't report progress",
                times_r,
                size=11.0,
                color=theme.subtext,
                align="center",
            )

        # Lyrics pair or empty note
        if lyric_pair is not None:
            cur_line, nxt_line = lyric_pair
            ly = times_r.y + 24.0
            _draw_text(
                cr,
                cur_line,
                _RectF(area.x, ly, area.w, 20.0),
                size=13.5,
                weight=700,
                color=theme.text,
                align="center",
            )
            if nxt_line:
                _draw_text(
                    cr,
                    nxt_line,
                    _RectF(area.x, ly + 20.0, area.w, 18.0),
                    size=11.5,
                    color=theme.subtext,
                    align="center",
                )
        elif no_lyrics_note is not None:
            _draw_text(
                cr,
                no_lyrics_note,
                _RectF(area.x, times_r.y + 30.0, area.w, 18.0),
                size=11.5,
                color=theme.subtext,
                align="center",
            )

        return False

    def _draw_art(
        self,
        cr: cairo.Context,
        art: _RectF,
        accent: Rgba,
        theme: Theme,
        phase: Optional[float],
    ) -> None:
        if phase is not None:
            cx, cy = art.x + art.w / 2.0, art.y + art.h / 2.0
            grad = cairo.RadialGradient(cx, cy, art.w * 0.15, cx, cy, art.w * 0.90)
            grad.add_color_stop_rgba(
                0.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, GLOW_ALPHA / 255.0
            )
            grad.add_color_stop_rgba(
                1.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.0
            )
            cr.save()
            cr.set_source(grad)
            cr.arc(cx, cy, art.w * 0.90, 0.0, math.tau)
            cr.fill()
            cr.restore()

        if self._art is not None:
            pw, ph = float(self._art.get_width()), float(self._art.get_height())
            if pw > 0.0 and ph > 0.0:
                scale = max(art.w / pw, art.h / ph)
                dw, dh = pw * scale, ph * scale
                cr.save()
                _round_rect(cr, art, ART_RADIUS)
                cr.clip()
                cr.translate(art.x + (art.w - dw) / 2.0, art.y + (art.h - dh) / 2.0)
                cr.scale(scale, scale)
                Gdk.cairo_set_source_pixbuf(cr, self._art, 0.0, 0.0)
                cr.paint()
                cr.restore()
        else:
            _round_rect(cr, art, ART_RADIUS)
            _set_rgba(cr, theme.text, 0x14 / 255.0)
            cr.fill()
            _draw_text(
                cr,
                "♪",
                art,
                size=28.0,
                weight=600,
                color=theme.subtext,
                align="center",
            )

        if phase is None:
            _round_rect(cr, art, ART_RADIUS)
            cr.set_source_rgba(0.0, 0.0, 0.0, PAUSED_SHADE / 255.0)
            cr.fill()

        # Corner badge with 3 rounded equaliser bars
        ring = _RectF(art.x + art.w - 22.0, art.y + art.h - 22.0, 30.0, 30.0)
        _round_rect(cr, ring, 10.0)
        _set_rgba(cr, Rgba(theme.tint.r, theme.tint.g, theme.tint.b, 0xFF))
        cr.fill()

        badge = ring.inset(3.0)
        _round_rect(cr, badge, 8.0)
        _set_rgba(cr, accent)
        cr.fill()

        ink = ink_on(accent)
        bar_w, gap, tall = 2.6, 2.4, badge.h * 0.56
        x0 = badge.x + (badge.w - 3.0 * bar_w - 2.0 * gap) / 2.0
        bottom = badge.y + (badge.h + tall) / 2.0
        _set_rgba(cr, ink)
        for i, level in enumerate(eq_bars(phase)):
            bh = tall * level
            _round_rect(cr, _RectF(x0 + i * (bar_w + gap), bottom - bh, bar_w, bh), bar_w / 2.0)
            cr.fill()

    def _draw_titles(
        self,
        cr: cairo.Context,
        r: _RectF,
        snap: MediaSnapshot,
        accent: Rgba,
        theme: Theme,
        pin: Optional[bool],
    ) -> None:
        mid = r.y + r.h / 2.0
        title_str = snap.title or "Unknown title"
        _draw_text(
            cr,
            title_str,
            _RectF(r.x, mid - 33.0, r.w, 26.0),
            size=17.5,
            weight=700,
            color=theme.text,
        )

        app_label = app_name(snap.app_id)
        second = snap.artist if snap.artist else app_label
        chip_app = app_label if snap.artist else ""
        opens = valid_player_id(snap.app_id)

        faint = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x16)
        hover_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x28)
        chip_sz = 10.5
        paused_w = (
            _measure_text(cr, "Paused", size=chip_sz, weight=600) + 2.0 * CHIP_PAD + 6.0
            if not snap.playing
            else 0.0
        )
        dots_w = _player_dots_width(snap.players) + 6.0 if snap.players > 1 else 0.0
        y = mid + 19.0
        x = r.x

        def _is_hovered(action: str) -> bool:
            return (
                self._hover_idx is not None
                and 0 <= self._hover_idx < len(self._hits)
                and self._hits[self._hover_idx].action == action
            )

        if chip_app:
            cw = min(
                _measure_text(cr, chip_app, size=chip_sz, weight=600) + 2.0 * CHIP_PAD,
                max(28.0, r.w - paused_w - dots_w),
            )
            rect = _RectF(x, y, cw, CHIP_H)
            _round_rect(cr, rect, CHIP_H / 2.0)
            _set_rgba(cr, hover_bg if (opens and _is_hovered("open_player")) else faint)
            cr.fill()
            _draw_text(
                cr,
                chip_app,
                _RectF(x + CHIP_PAD, y, max(0.0, cw - 2.0 * CHIP_PAD), CHIP_H),
                size=chip_sz,
                weight=600,
                color=theme.subtext,
                align="center",
            )
            if opens:
                self._hits.append(
                    _HitRegion(_RectF(x - 3.0, y - 2.0, cw + 6.0, CHIP_H + 4.0), "open_player", radius=CHIP_H / 2.0)
                )
            x += cw + 6.0

        if not snap.playing:
            pw = max(36.0, paused_w - 6.0)
            rect = _RectF(x, y, pw, CHIP_H)
            _round_rect(cr, rect, CHIP_H / 2.0)
            _set_rgba(cr, Rgba(accent.r, accent.g, accent.b, 0x26))
            cr.fill()
            _draw_text(cr, "Paused", rect, size=chip_sz, weight=600, color=accent, align="center")
            x += paused_w

        if snap.players > 1:
            n = min(snap.players, PLAYER_DOTS_MAX)
            at = min(snap.player, n - 1)
            pill_w = _player_dots_width(snap.players)
            pill = _RectF(x, y, pill_w, CHIP_H)
            _round_rect(cr, pill, CHIP_H / 2.0)
            _set_rgba(cr, hover_bg if _is_hovered("switch") else faint)
            cr.fill()
            for i in range(n):
                rad = 3.2 if i == at else 2.4
                col = accent if i == at else theme.subtext
                cr.new_sub_path()
                cr.arc(x + CHIP_PAD + 3.0 + i * DOT_STEP, y + CHIP_H / 2.0, rad, 0.0, math.tau)
                _set_rgba(cr, col)
                cr.fill()
            self._hits.append(
                _HitRegion(_RectF(x - 3.0, y - 4.0, pill_w + 6.0, CHIP_H + 8.0), "switch", radius=CHIP_H / 2.0)
            )
            x += dots_w

        line_r = _RectF(r.x, mid - 5.0, r.w, 20.0)
        if pin is not None:
            label = "Pinned" if pin else "Pin lyrics"
            pw = min(
                _measure_text(cr, label, size=chip_sz, weight=600) + 2.0 * CHIP_PAD + PIN_SPACE,
                max(40.0, r.w - 10.0),
            )
            if x + pw <= r.x + r.w:
                p_rect = _RectF(x, y, pw, CHIP_H)
            else:
                line_r.w = max(20.0, line_r.w - (pw + 10.0))
                p_rect = _RectF(r.x + r.w - pw, line_r.y + 1.0, pw, CHIP_H)
            fg = ink_on(accent) if pin else theme.subtext
            bg = accent if pin else (hover_bg if _is_hovered("pin_lyrics") else faint)
            _round_rect(cr, p_rect, CHIP_H / 2.0)
            _set_rgba(cr, bg)
            cr.fill()
            _draw_pin_glyph(cr, p_rect.x + CHIP_PAD + 4.5, p_rect.y + p_rect.h / 2.0, fg)
            _draw_text(
                cr,
                label,
                _RectF(p_rect.x + PIN_SPACE, p_rect.y, max(0.0, p_rect.w - PIN_SPACE - 4.0), p_rect.h),
                size=chip_sz,
                weight=600,
                color=fg,
                align="center",
            )
            self._hits.append(_HitRegion(p_rect, "pin_lyrics", radius=CHIP_H / 2.0))

        w_second = _draw_text(cr, second, line_r, size=13.0, weight=600, color=accent)
        if opens and not chip_app and second:
            hit_w = min(w_second + 10.0, line_r.w)
            self._hits.append(
                _HitRegion(_RectF(line_r.x - 5.0, line_r.y, hit_w, line_r.h), "open_player", radius=6.0)
            )

    def _draw_controls(
        self,
        cr: cairo.Context,
        r: _RectF,
        playing: bool,
        accent: Rgba,
        theme: Theme,
        glow: Optional[tuple[str, float]],
    ) -> None:
        cy = r.y + CONTROLS_CY
        right = r.x + r.w
        prev_x = right - PREV_FROM_RIGHT
        play_x = right - PLAY_FROM_RIGHT
        next_x = right - NEXT_FROM_RIGHT

        hovered_action = (
            self._hits[self._hover_idx].action
            if (self._hover_idx is not None and 0 <= self._hover_idx < len(self._hits))
            else None
        )

        # Hover light circles
        for cx, rad, act in (
            (prev_x, BUTTON_R, "prev"),
            (play_x, PLAY_LIGHT_R, "play_pause"),
            (next_x, BUTTON_R, "next"),
        ):
            if hovered_action == act:
                cr.new_sub_path()
                cr.arc(cx, cy, rad, 0.0, math.tau)
                _set_rgba(cr, theme.text, 0x18 / 255.0)
                cr.fill()

        # Fading press glow
        if glow is not None:
            g_act, k = glow
            gx = {"prev": prev_x, "play_pause": play_x, "next": next_x}.get(g_act)
            if gx is not None:
                cr.new_sub_path()
                cr.arc(gx, cy, BUTTON_R * (0.9 + 0.35 * (1.0 - k)), 0.0, math.tau)
                _set_rgba(cr, theme.text, (k * 64.0) / 255.0)
                cr.fill()

        _draw_skip_glyph(cr, prev_x, cy, 18.0, -1.0, theme.text)
        cr.new_sub_path()
        cr.arc(play_x, cy, PLAY_R, 0.0, math.tau)
        _set_rgba(cr, accent)
        cr.fill()
        ink = ink_on(accent)
        if playing:
            _draw_pause_glyph(cr, play_x, cy, 18.0, ink)
        else:
            _draw_play_glyph(cr, play_x + 1.8, cy, 18.0, ink)
        _draw_skip_glyph(cr, next_x, cy, 18.0, 1.0, theme.text)

        for cx, rad, act in (
            (prev_x, BUTTON_R, "prev"),
            (play_x, PLAY_LIGHT_R, "play_pause"),
            (next_x, BUTTON_R, "next"),
        ):
            self._hits.append(
                _HitRegion(_RectF(cx - rad, cy - rad, 2.0 * rad, 2.0 * rad), act, radius=rad)
            )

    def _draw_volume(
        self,
        cr: cairo.Context,
        r: _RectF,
        accent: Rgba,
        theme: Theme,
    ) -> None:
        self._look_volume_again()
        if self._volume is None:
            return
        level, muted = self._volume
        y = r.y + r.h - 10.0
        icon_r = _RectF(r.x + 4.0, y - 10.0, 20.0, 20.0)
        _draw_speaker_glyph(cr, icon_r.x + 10.0, y, level, muted, theme.subtext)
        self._hits.append(_HitRegion(icon_r, "mute", radius=10.0))

        bx = icon_r.x + icon_r.w + 8.0
        bw = max(20.0, r.x + r.w - 10.0 - bx)
        track_h = 4.0
        track = _RectF(bx, y - track_h / 2.0, bw, track_h)
        _round_rect(cr, track, track_h / 2.0)
        _set_rgba(cr, theme.text, 0x26 / 255.0)
        cr.fill()

        fill_w = bw * _clamp(level, 0.0, 1.0)
        if fill_w > 0.5:
            _round_rect(cr, _RectF(bx, track.y, fill_w, track_h), track_h / 2.0)
            _set_rgba(cr, theme.subtext if muted else accent)
            cr.fill()

        thumb_x = bx + fill_w
        cr.new_sub_path()
        cr.arc(thumb_x, y, 5.5, 0.0, math.tau)
        _set_rgba(cr, theme.text)
        cr.fill()

        grab = _RectF(bx, y - 11.0, bw, 22.0)
        self._volume_bar = grab
        self._hits.append(_HitRegion(grab, "volume", radius=6.0, drag=True))

    def _draw_seek(
        self,
        cr: cairo.Context,
        x: float,
        w: float,
        y: float,
        frac: float,
        phase: Optional[float],
        accent: Rgba,
        theme: Theme,
    ) -> None:
        x0 = x + 1.5
        x1 = x + w - 1.5
        thumb = x0 + (x1 - x0) * _clamp(frac, 0.0, 1.0)
        cr.save()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(3.0)

        # Played portion (animated sine wave while playing, flat line when paused)
        end_played = thumb - 6.0
        if end_played > x0:
            amp = WAVE_AMP if phase is not None else 0.0
            ph = phase if phase is not None else 0.0
            cr.new_path()
            cur_x = x0
            first = True
            while cur_x <= end_played:
                offset = amp * math.sin((cur_x - x0) / WAVE_LEN * math.tau - ph)
                if first:
                    cr.move_to(cur_x, y + offset)
                    first = False
                else:
                    cr.line_to(cur_x, y + offset)
                cur_x += WAVE_STEP_PX
            if cur_x - WAVE_STEP_PX < end_played:
                offset = amp * math.sin((end_played - x0) / WAVE_LEN * math.tau - ph)
                cr.line_to(end_played, y + offset)
            col = accent if phase is not None else Rgba(accent.r, accent.g, accent.b, 0xA0)
            _set_rgba(cr, col)
            cr.stroke()

        # Remaining portion
        start_rest = thumb + 6.0
        if start_rest < x1:
            cr.new_path()
            cr.move_to(start_rest, y)
            cr.line_to(x1, y)
            _set_rgba(cr, theme.text, 0x2E / 255.0)
            cr.stroke()

        # Vertical pill thumb
        _round_rect(cr, _RectF(thumb - 2.0, y - 8.0, 4.0, 16.0), 2.0)
        _set_rgba(cr, theme.text)
        cr.fill()
        cr.restore()

    def _draw_empty(self, cr: cairo.Context, area: _RectF, theme: Theme) -> None:
        self._ensure_places()
        if not shutil.which("playerctl"):
            _draw_text(
                cr,
                "Install playerctl to control media playback",
                _RectF(area.x, area.y + area.h / 2.0 - 12.0, area.w, 24.0),
                size=12.5,
                color=theme.subtext,
                align="center",
            )
            return

        y_cursor = area.y + 8.0
        if self._last_played is not None:
            card = _RectF(area.x, y_cursor, area.w, 56.0)
            _round_rect(cr, card, 14.0)
            _set_rgba(cr, theme.text, 0x10 / 255.0)
            cr.fill()

            art_r = _RectF(card.x + 10.0, card.y + 8.0, 40.0, 40.0)
            if self._last_played.art is not None:
                pw = float(self._last_played.art.get_width())
                ph = float(self._last_played.art.get_height())
                if pw > 0.0 and ph > 0.0:
                    scale = max(art_r.w / pw, art_r.h / ph)
                    cr.save()
                    _round_rect(cr, art_r, 8.0)
                    cr.clip()
                    cr.translate(art_r.x + (art_r.w - pw * scale) / 2.0, art_r.y + (art_r.h - ph * scale) / 2.0)
                    cr.scale(scale, scale)
                    Gdk.cairo_set_source_pixbuf(cr, self._last_played.art, 0.0, 0.0)
                    cr.paint()
                    cr.restore()
            else:
                _round_rect(cr, art_r, 8.0)
                _set_rgba(cr, theme.text, 0x14 / 255.0)
                cr.fill()
                _draw_text(cr, "♪", art_r, size=18.0, color=theme.subtext, align="center")

            tx = art_r.x + art_r.w + 12.0
            tw = max(40.0, card.x + card.w - tx - 14.0)
            _draw_text(cr, "Last played", _RectF(tx, card.y + 6.0, tw, 13.0), size=10.5, weight=600, color=theme.subtext)
            _draw_text(cr, self._last_played.title, _RectF(tx, card.y + 20.0, tw, 16.0), size=13.0, weight=700, color=theme.text)
            if self._last_played.artist:
                _draw_text(cr, self._last_played.artist, _RectF(tx, card.y + 36.0, tw, 14.0), size=11.0, color=theme.subtext)
            y_cursor += 68.0
        else:
            _draw_text(
                cr,
                "Nothing playing",
                _RectF(area.x, y_cursor + 4.0, area.w, 22.0),
                size=15.0,
                weight=700,
                color=theme.text,
                align="center",
            )
            _draw_text(
                cr,
                "Open a player to get started",
                _RectF(area.x, y_cursor + 26.0, area.w, 16.0),
                size=11.5,
                color=theme.subtext,
                align="center",
            )
            y_cursor += 56.0

        if not self._places:
            return
        count = len(self._places)
        gap = 8.0
        tile_h = min(84.0, max(54.0, area.y + area.h - y_cursor - 6.0))
        tile_w = (area.w - gap * (count - 1)) / float(count)
        for idx, place in enumerate(self._places):
            tile = _RectF(area.x + idx * (tile_w + gap), y_cursor, tile_w, tile_h)
            is_hov = (
                self._hover_idx is not None
                and 0 <= self._hover_idx < len(self._hits)
                and self._hits[self._hover_idx].action == "listen"
                and self._hits[self._hover_idx].payload == idx
            )
            _round_rect(cr, tile, 14.0)
            _set_rgba(cr, theme.text, (0x20 if is_hov else 0x12) / 255.0)
            cr.fill()

            logo_sz = 32.0 if self._icons_only else 28.0
            lx = tile.x + (tile.w - logo_sz) / 2.0
            ly = tile.y + (
                (tile.h - logo_sz) / 2.0
                if self._icons_only
                else (tile.h - logo_sz - 20.0) / 2.0
            )
            icon_pb = self._place_icons.get(place.key)
            if icon_pb is not None:
                pw, ph = float(icon_pb.get_width()), float(icon_pb.get_height())
                if pw > 0.0 and ph > 0.0:
                    sc = min(logo_sz / pw, logo_sz / ph)
                    cr.save()
                    cr.translate(lx + (logo_sz - pw * sc) / 2.0, ly + (logo_sz - ph * sc) / 2.0)
                    cr.scale(sc, sc)
                    Gdk.cairo_set_source_pixbuf(cr, icon_pb, 0.0, 0.0)
                    cr.paint()
                    cr.restore()
            else:
                _round_rect(cr, _RectF(lx, ly, logo_sz, logo_sz), logo_sz * 0.30)
                cr.set_source_rgb(*place.rgb)
                cr.fill()
                _draw_text(
                    cr,
                    place.monogram,
                    _RectF(lx, ly, logo_sz, logo_sz),
                    size=logo_sz * 0.48,
                    weight=700,
                    color=WHITE,
                    align="center",
                )

            if not self._icons_only:
                _draw_text(
                    cr,
                    place.name,
                    _RectF(tile.x + 4.0, ly + logo_sz + 5.0, tile.w - 8.0, 15.0),
                    size=10.5,
                    weight=600,
                    color=theme.text,
                    align="center",
                )

            self._hits.append(_HitRegion(tile, "listen", payload=idx, radius=14.0))

    # --- Pointer & wheel events ---

    def _hit_at(self, px: float, py: float) -> Optional[int]:
        for idx in range(len(self._hits) - 1, -1, -1):
            if self._hits[idx].rect.contains(px, py):
                return idx
        return None

    def _on_button_press(self, _widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        hit_idx = self._hit_at(event.x, event.y)
        if hit_idx is None:
            return False
        region = self._hits[hit_idx]
        if region.action == "seek" and self._seek_rect is not None:
            self._drag_seek = _clamp((event.x - self._seek_rect.x) / max(1.0, self._seek_rect.w), 0.0, 1.0)
            self._redraw()
            return True
        if region.action == "volume" and self._volume_bar is not None:
            frac = _clamp((event.x - self._volume_bar.x) / max(1.0, self._volume_bar.w), 0.0, 1.0)
            self._drag_vol = frac
            self._apply_volume(frac, force=False)
            return True
        if region.action in ("prev", "play_pause", "next", "switch"):
            self._trigger_music_action(region.action)
            return True
        if region.action == "mute":
            self._toggle_mute()
            return True
        if region.action == "pin_lyrics":
            self._toggle_pin_lyrics()
            return True
        if region.action == "open_player":
            self._open_player_window()
            return True
        if region.action == "listen" and isinstance(region.payload, int):
            if 0 <= region.payload < len(self._places):
                self._launch_place(self._places[region.payload])
            return True
        return False

    def _on_motion(self, _widget: Gtk.DrawingArea, event: Gdk.EventMotion) -> bool:
        if self._drag_seek is not None and self._seek_rect is not None:
            self._drag_seek = _clamp(
                (event.x - self._seek_rect.x) / max(1.0, self._seek_rect.w), 0.0, 1.0
            )
            self._redraw()
            return True
        if self._drag_vol is not None and self._volume_bar is not None:
            frac = _clamp(
                (event.x - self._volume_bar.x) / max(1.0, self._volume_bar.w), 0.0, 1.0
            )
            self._drag_vol = frac
            self._apply_volume(frac, force=False)
            return True

        self._over_volume = (
            self._volume_bar is not None and self._volume_bar.contains(event.x, event.y)
        )
        nxt_hover = self._hit_at(event.x, event.y)
        if nxt_hover != self._hover_idx:
            self._hover_idx = nxt_hover
            self._redraw()
        return False

    def _on_button_release(self, _widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        if self._drag_seek is not None:
            frac = self._drag_seek
            self._drag_seek = None
            self._trigger_music_action("seek", value=frac)
            return True
        if self._drag_vol is not None:
            frac = self._drag_vol
            self._drag_vol = None
            self._apply_volume(frac, force=True)
            return True
        return False

    def _on_leave(self, _widget: Gtk.DrawingArea, _event: Any) -> bool:
        self._over_volume = False
        if self._hover_idx is not None:
            self._hover_idx = None
            self._redraw()
        return False

    def _on_scroll(self, _widget: Gtk.DrawingArea, event: Gdk.EventScroll) -> bool:
        if not self._over_volume or self._volume is None:
            return False
        delta = 0.0
        if event.direction == Gdk.ScrollDirection.UP:
            delta = 120.0
        elif event.direction == Gdk.ScrollDirection.DOWN:
            delta = -120.0
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if ok:
                delta = -dy * 120.0
        if delta == 0.0:
            return False
        nxt = step_volume(self._volume[0], delta)
        self._apply_volume(nxt, force=False)
        return True

    def _on_grab_broken(self, _widget: Gtk.DrawingArea, _event: Any) -> bool:
        self._drag_seek = None
        self._drag_vol = None
        self._redraw()
        return False
