"""Task Manager panel: metric tiles with sparklines, app list, and safe End task."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import cairo

try:
    import psutil
except ImportError:  # pragma: no cover - optional graceful fallback
    psutil = None  # type: ignore[assignment]

from pillqube.core import config as config_mod
from pillqube.core.config import Rgba, SortBy
from pillqube.core.constants import PanelId
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

# Sizing & formatting constants
MIB = 1024 * 1024
GIB = 1024 * MIB
HISTORY_LEN = 60
TILE_H_PX = 58
TILE_VALUE_PX = 12.0
TILE_LABEL_PX = 10.0
RATE_FLOOR = 256.0 * 1024.0  # 256 KB/s keeps idle sparklines calm

# Timing constants
SETTLE_DELAY_S = 0.20
FIRST_DELTA_S = 0.40
SAMPLE_INTERVAL_S = 1.0
GPU_SMI_INTERVAL_S = 3.0
FORCE_AFTER_MS = 5000
MAX_SEARCH_RESULTS = 50

# Metric colours
C_MEM = Rgba(0xB3, 0x8C, 0xFF, 0xFF)
C_GPU = Rgba(0x5C, 0xE0, 0x8A, 0xFF)
C_NPU = Rgba(0x4D, 0xD0, 0xC3, 0xFF)
C_DISK = Rgba(0xFF, 0xB8, 0x4D, 0xFF)
C_NET = Rgba(0x4D, 0xA6, 0xFF, 0xFF)
C_HOT = Rgba(0xFF, 0xB8, 0x4D, 0xFF)
C_DANGER = Rgba(0xFF, 0x45, 0x3A, 0xFF)
C_WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)

# Processes that should never be offered an End task button
_PROTECTED_NAMES: frozenset[str] = frozenset(
    (
        "systemd",
        "init",
        "kthreadd",
        "xorg",
        "xwayland",
        "cinnamon",
        "cinnamon-session",
        "cinnamon-session-binary",
        "cinnamon-screensaver",
        "cinnamon-killer-daemon",
        "gnome-shell",
        "gnome-session-binary",
        "gnome-keyring-daemon",
        "mate-session",
        "xfce4-session",
        "muffin",
        "metacity",
        "marco",
        "xfwm4",
        "kwin_x11",
        "kwin_wayland",
        "nemo-desktop",
        "dbus-daemon",
        "dbus-broker",
        "pulseaudio",
        "pipewire",
        "pipewire-pulse",
        "wireplumber",
        "lightdm",
        "mdm",
        "gdm",
        "gdm3",
        "sddm",
        "networkmanager",
        "polkitd",
        "systemd-journald",
        "systemd-logind",
        "systemd-udevd",
        "udevd",
        "at-spi-bus-launcher",
        "at-spi2-registryd",
        "gvfsd",
        "gvfsd-fuse",
        "dconf-service",
        "ibus-daemon",
        "xdg-desktop-portal",
        "xdg-permission-store",
        "flatpak-session-helper",
    )
)
_PROTECTED_PREFIXES: tuple[str, ...] = ("csd-", "systemd-")

_FRIENDLY_NAMES: dict[str, str] = {
    "firefox": "Firefox",
    "firefox-esr": "Firefox",
    "chrome": "Chrome",
    "google-chrome": "Chrome",
    "chromium": "Chromium",
    "chromium-browser": "Chromium",
    "brave": "Brave",
    "brave-browser": "Brave",
    "vivaldi-bin": "Vivaldi",
    "opera": "Opera",
    "code": "VS Code",
    "codium": "VSCodium",
    "soffice.bin": "LibreOffice",
    "libreoffice": "LibreOffice",
    "nemo": "Files (Nemo)",
    "nautilus": "Files",
    "thunar": "Thunar",
    "dolphin": "Dolphin",
    "gnome-terminal-server": "Terminal",
    "gnome-terminal": "Terminal",
    "mate-terminal": "Terminal",
    "xfce4-terminal": "Terminal",
    "konsole": "Konsole",
    "alacritty": "Alacritty",
    "kitty": "Kitty",
    "spotify": "Spotify",
    "vlc": "VLC",
    "mpv": "mpv",
    "celluloid": "Celluloid",
    "rhythmbox": "Rhythmbox",
    "gimp": "GIMP",
    "inkscape": "Inkscape",
    "blender": "Blender",
    "obs": "OBS Studio",
    "discord": "Discord",
    "telegram-desktop": "Telegram",
    "thunderbird": "Thunderbird",
    "gedit": "Text Editor",
    "xed": "Text Editor",
    "gnome-system-monitor": "System Monitor",
    "python3": "Python",
    "python": "Python",
}

_SYSTEM_MONITORS: tuple[str, ...] = (
    "gnome-system-monitor",
    "mate-system-monitor",
    "xfce4-taskmanager",
    "plasma-systemmonitor",
    "ksysguard",
    "lxtask",
)

_SKIP_HELPERS: frozenset[str] = frozenset(("sh", "dash", "env", "python", "python3"))
_PROC_CT_EPSILON = 0.5
_NUM_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _is_protected_name(name_low: str, exe_low: str = "") -> bool:
    for candidate in (name_low, exe_low):
        if not candidate:
            continue
        if candidate in _PROTECTED_NAMES or candidate.startswith(_PROTECTED_PREFIXES):
            return True
    return False


# --- Formatting & pure history helpers ---


def fmt_mem(byte_count: int) -> str:
    safe = max(0, int(byte_count))
    if safe < GIB:
        return f"{safe // MIB} MB"
    return f"{safe / float(GIB):.1f} GB"


def fmt_rate(bps: int) -> str:
    safe = max(0, int(bps))
    if safe < MIB:
        return f"{safe // 1024} KB/s"
    if safe < GIB:
        return f"{safe / float(MIB):.1f} MB/s"
    return f"{safe / float(GIB):.1f} GB/s"


def _value_font_size(measured_w: float, room_w: float) -> float:
    if measured_w <= 0.0 or room_w <= 0.0 or measured_w <= room_w:
        return TILE_VALUE_PX
    return max(8.5, TILE_VALUE_PX * (room_w / measured_w))


class History:
    """Rolling 60-point metric buffer for tile sparklines."""

    def __init__(self, length: int = HISTORY_LEN) -> None:
        self._length = max(2, int(length))
        self._values: deque[float] = deque(maxlen=self._length)

    def push(self, value: float) -> None:
        val = max(0.0, float(value))
        if not self._values:
            # First sample spans the whole tile immediately.
            self._values.extend([val] * (self._length - 1))
        self._values.append(val)

    def points(self, floor: float) -> list[float]:
        if not self._values:
            return []
        peak = max(floor, *self._values)
        if peak <= 0.0:
            return [0.0] * len(self._values)
        return [v / peak for v in self._values]


# --- Process & End-task state machine ---


@dataclass(frozen=True)
class ProcId:
    pid: int
    create_time: float


@dataclass(frozen=True)
class AppRow:
    key: str
    display: str
    exe_name: str
    icon_str: Optional[str]
    procs: tuple[ProcId, ...]
    cpu: float
    mem: int
    protected: bool = False
    admin: bool = False


@dataclass
class SystemSample:
    cpu: float = 0.0
    mem_used: int = 0
    mem_total: int = 0
    gpu: Optional[float] = None
    gpu_temp_c: Optional[int] = None
    npu: Optional[float] = None
    disk_bps: int = 0
    net_bps: int = 0
    apps: list[AppRow] = field(default_factory=list)
    reading: bool = True


class EndStateKind(str, Enum):
    IDLE = "idle"
    CONFIRM = "confirm"
    CLOSING = "closing"
    OFFER_FORCE = "offer_force"


@dataclass(frozen=True)
class EndState:
    kind: EndStateKind = EndStateKind.IDLE
    key: Optional[str] = None
    started_ms: int = 0


def end_target(state: EndState) -> Optional[str]:
    return None if state.kind is EndStateKind.IDLE else state.key


def _friendly_app_name(exe_name: str, fallback: str) -> str:
    lower = exe_name.lower()
    if lower in _FRIENDLY_NAMES:
        return _FRIENDLY_NAMES[lower]
    base = Path(fallback).name if fallback else exe_name
    cleaned = re.sub(r"[-_]+", " ", base).strip()
    if not cleaned:
        return exe_name or "App"
    if cleaned.islower():
        return cleaned[0].upper() + cleaned[1:]
    return cleaned


def _verify_killable_proc(proc_id: ProcId, my_pid: int, my_uid: int) -> bool:
    if psutil is None or proc_id.pid <= 1 or proc_id.pid == my_pid:
        return False
    try:
        proc = psutil.Process(proc_id.pid)
        with proc.oneshot():
            if abs(proc.create_time() - proc_id.create_time) > _PROC_CT_EPSILON:
                return False
            if proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if proc.ppid() == 2:
                return False
            if proc.uids().real != my_uid:
                return False
            name_low = (proc.name() or "").lower()
            try:
                exe_low = Path(proc.exe() or "").name.lower()
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                exe_low = ""
            if _is_protected_name(name_low, exe_low):
                return False
            return proc.is_running()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return False


def _filter_killable_procs(procs: tuple[ProcId, ...]) -> tuple[ProcId, ...]:
    my_pid = os.getpid()
    my_uid = os.getuid()
    return tuple(p for p in procs if _verify_killable_proc(p, my_pid, my_uid))


def _same_proc_alive(proc_id: ProcId) -> bool:
    if psutil is None or proc_id.pid <= 1:
        return False
    try:
        proc = psutil.Process(proc_id.pid)
        if abs(proc.create_time() - proc_id.create_time) > _PROC_CT_EPSILON:
            return False
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return proc.is_running()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return False


def _any_alive(procs: tuple[ProcId, ...]) -> bool:
    return any(_same_proc_alive(p) for p in procs)


def _signal_procs(procs: tuple[ProcId, ...], sig: int) -> int:
    """Send ``sig`` only to verified, owned, live, non-protected matching processes."""
    if psutil is None:
        return 0
    my_pid = os.getpid()
    my_uid = os.getuid()
    sent = 0
    for proc_id in procs:
        if not _verify_killable_proc(proc_id, my_pid, my_uid):
            continue
        try:
            os.kill(proc_id.pid, sig)
            sent += 1
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return sent


def _open_system_monitor() -> None:
    for binary in _SYSTEM_MONITORS:
        if shutil.which(binary):
            try:
                subprocess.Popen(
                    [binary],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                logger.debug("could not launch %s: %s", binary, exc)
            return


# --- Lightweight Linux icon, GPU & NPU probes ---


def _build_desktop_icon_map() -> dict[str, str]:
    """Map executable/desktop names to serialized Gio.Icon strings once per session."""
    icon_map: dict[str, str] = {}
    try:
        all_apps = Gio.AppInfo.get_all()
    except Exception:  # noqa: BLE001
        return icon_map

    for info in all_apps:
        gicon = info.get_icon()
        if gicon is None:
            continue
        try:
            icon_str = gicon.to_string()
        except Exception:  # noqa: BLE001
            continue
        if not icon_str:
            continue

        keys: list[str] = []
        exe = info.get_executable()
        if exe:
            base = Path(exe).name.lower()
            if base and base not in _SKIP_HELPERS:
                keys.append(base)

        cmd = info.get_commandline() or ""
        tokens = cmd.split()
        if tokens:
            first = Path(tokens[0].strip('"')).name.lower()
            if first and first not in _SKIP_HELPERS:
                keys.append(first)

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
            if key and key not in icon_map:
                icon_map[key] = icon_str
    return icon_map


def _read_int_file(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _probe_sysfs_gpu() -> tuple[Optional[float], Optional[int]]:
    """Read AMD/Intel sysfs GPU utilization and temperature without spawning tools."""
    drm = Path("/sys/class/drm")
    if not drm.is_dir():
        return (None, None)
    try:
        cards = sorted(p for p in drm.iterdir() if re.fullmatch(r"card\d+", p.name))
    except OSError:
        return (None, None)

    temp_only: Optional[int] = None
    for card in cards:
        dev = card / "device"
        busy = _read_int_file(dev / "gpu_busy_percent")
        temp_c: Optional[int] = None
        hwmon_root = dev / "hwmon"
        if hwmon_root.is_dir():
            try:
                for hm in sorted(hwmon_root.iterdir()):
                    raw_t = _read_int_file(hm / "temp1_input")
                    if raw_t is not None and 0 < raw_t < 150_000:
                        temp_c = round(raw_t / 1000.0)
                        break
            except OSError:
                pass
        if busy is not None:
            return (float(max(0, min(100, busy))), temp_c)
        if temp_c is not None and temp_only is None:
            temp_only = temp_c
    return (None, temp_only)


def _probe_sysfs_npu() -> Optional[float]:
    accel = Path("/sys/class/accel")
    if not accel.is_dir():
        return None
    try:
        devices = sorted(accel.iterdir())
    except OSError:
        return None
    for dev in devices:
        val = _read_int_file(dev / "device" / "busy_percent")
        if val is not None:
            return float(max(0, min(100, val)))
    return None


def _parse_smi_number(raw: str) -> Optional[float]:
    text = raw.strip()
    if not _NUM_RE.fullmatch(text):
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


class _GpuProbe:
    """Zero-leak GPU probe: sysfs first, throttled nvidia-smi fallback if supported."""

    def __init__(self) -> None:
        self._smi_path: Optional[str] = shutil.which("nvidia-smi")
        self._smi_failures: int = 0
        self._smi_last_poll: float = 0.0
        self._last_gpu: Optional[float] = None
        self._last_temp: Optional[int] = None

    def read(self) -> tuple[Optional[float], Optional[int]]:
        busy, temp_c = _probe_sysfs_gpu()
        if busy is not None or temp_c is not None:
            self._last_gpu, self._last_temp = busy, temp_c
            return (busy, temp_c)

        if self._smi_path is None or self._smi_failures >= 2:
            return (None, None)

        now = time.monotonic()
        if (now - self._smi_last_poll) < GPU_SMI_INTERVAL_S and self._smi_last_poll > 0.0:
            return (self._last_gpu, self._last_temp)
        self._smi_last_poll = now

        try:
            proc = subprocess.run(
                [
                    self._smi_path,
                    "--query-gpu=utilization.gpu,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=1.0,
                env=_cmd_env(),
                check=False,
            )
        except (subprocess.SubprocessError, OSError):
            self._smi_failures += 1
            return (self._last_gpu, self._last_temp)

        if proc.returncode != 0 or not proc.stdout.strip():
            self._smi_failures += 1
            return (self._last_gpu, self._last_temp)

        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        parsed_gpu: Optional[float] = None
        parsed_temp: Optional[int] = None
        if len(parts) >= 1:
            num = _parse_smi_number(parts[0])
            if num is not None:
                parsed_gpu = max(0.0, min(100.0, num))
        if len(parts) >= 2:
            num_t = _parse_smi_number(parts[1])
            if num_t is not None and 0.0 < num_t < 150.0:
                parsed_temp = int(round(num_t))

        if parsed_gpu is None and parsed_temp is None:
            self._smi_failures += 1
            return (None, None)

        self._smi_failures = 0
        self._last_gpu = parsed_gpu
        self._last_temp = parsed_temp
        return (parsed_gpu, parsed_temp)


# --- Filtering & sorting ---


def filter_and_sort_apps(
    all_apps: list[AppRow],
    sort_by: SortBy,
    query: str,
    rows_limit: int,
) -> list[AppRow]:
    needle = query.strip().lower()
    if needle:
        filtered = [
            row
            for row in all_apps
            if needle in row.display.lower() or needle in row.key.lower()
        ]
    else:
        filtered = list(all_apps)

    if sort_by is SortBy.MEMORY:
        filtered.sort(key=lambda r: (-r.mem, -r.cpu, r.display.lower()))
    else:
        filtered.sort(key=lambda r: (-r.cpu, -r.mem, r.display.lower()))

    cap = MAX_SEARCH_RESULTS if needle else max(1, int(rows_limit))
    return filtered[:cap]


# --- Cairo metric tile ---


class _MetricTile(Gtk.DrawingArea):
    """Rounded card displaying a metric label, formatted value, and 60-pt area chart."""

    def __init__(self, label: str, colour: Rgba, floor: float) -> None:
        super().__init__()
        self._label = label
        self._colour = colour
        self._floor = floor
        self._value = "—"
        self._history = History(HISTORY_LEN)
        self._theme = config_mod.Theme()
        self.set_size_request(70, TILE_H_PX)
        self.set_hexpand(True)
        self.connect("draw", self._on_draw)

    def set_theme(self, theme: config_mod.Theme) -> None:
        self._theme = theme
        self.queue_draw()

    def set_accent(self, colour: Rgba) -> None:
        self._colour = colour

    def record(self, value_text: str, raw_numeric: float, *, push: bool = True) -> None:
        self._value = value_text
        if push:
            self._history.push(raw_numeric)
        self.queue_draw()

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        if w <= 8.0 or h <= 8.0:
            return False

        theme = self._theme
        self._rounded_rect(cr, 0.0, 0.0, w, h, 10.0)
        cr.set_source_rgba(
            theme.text.r / 255.0,
            theme.text.g / 255.0,
            theme.text.b / 255.0,
            0x12 / 255.0,
        )
        cr.fill()

        # Header row: label left, value right (shrinking value cleanly if tight)
        pad_x = 9.0
        line_w = max(10.0, w - 2.0 * pad_x)
        baseline_y = 16.0

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(TILE_LABEL_PX)
        lbl_ext = cr.text_extents(self._label)
        cr.set_source_rgba(
            theme.subtext.r / 255.0,
            theme.subtext.g / 255.0,
            theme.subtext.b / 255.0,
            theme.subtext.a / 255.0,
        )
        cr.move_to(pad_x, baseline_y)
        cr.show_text(self._label)

        cr.set_font_size(TILE_VALUE_PX)
        val_ext = cr.text_extents(self._value)
        room_w = max(10.0, line_w - lbl_ext.x_advance - 5.0)
        val_size = _value_font_size(val_ext.x_advance, room_w)
        cr.set_font_size(val_size)
        val_ext = cr.text_extents(self._value)
        cr.set_source_rgba(
            theme.text.r / 255.0,
            theme.text.g / 255.0,
            theme.text.b / 255.0,
            theme.text.a / 255.0,
        )
        cr.move_to(w - pad_x - val_ext.x_advance, baseline_y)
        cr.show_text(self._value)

        # Area sparkline
        points = self._history.points(self._floor)
        if len(points) < 2:
            return False

        sx = 7.0
        sy = 24.0
        sw = max(4.0, w - 14.0)
        sh = max(6.0, h - 29.0)
        bottom = sy + sh
        step = sw / float(HISTORY_LEN - 1)
        start_offset = HISTORY_LEN - len(points)

        cr.save()
        self._rounded_rect(cr, sx, sy, sw, sh, 4.0)
        cr.clip()

        coords = [
            (sx + (start_offset + idx) * step, bottom - max(0.0, min(1.0, pt)) * (sh - 2.0))
            for idx, pt in enumerate(points)
        ]

        # Filled area with subtle vertical gradient
        cr.move_to(coords[0][0], bottom)
        for px, py in coords:
            cr.line_to(px, py)
        cr.line_to(coords[-1][0], bottom)
        cr.close_path()

        r, g, b = self._colour.r / 255.0, self._colour.g / 255.0, self._colour.b / 255.0
        grad = cairo.LinearGradient(0.0, sy, 0.0, bottom)
        grad.add_color_stop_rgba(0.0, r, g, b, 0.34)
        grad.add_color_stop_rgba(1.0, r, g, b, 0.03)
        cr.set_source(grad)
        cr.fill()

        # Crisp top stroke
        cr.move_to(coords[0][0], coords[0][1])
        for px, py in coords[1:]:
            cr.line_to(px, py)
        cr.set_source_rgba(r, g, b, 0.95)
        cr.set_line_width(1.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
        cr.restore()
        return False

    @staticmethod
    def _rounded_rect(
        cr: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float,
    ) -> None:
        if w <= 0.0 or h <= 0.0:
            return
        r = max(0.0, min(radius, w / 2.0, h / 2.0))
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
        cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
        cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
        cr.close_path()


# --- Row widget cache ---


@dataclass
class _RowRefs:
    box: Gtk.Box
    cpu_lbl: Gtk.Label
    mem_lbl: Gtk.Label
    action_box: Gtk.Box
    action_sig: tuple[Any, ...]


# --- Task Manager Panel ---


class TaskPanel(BasePanel):
    """GTK 3 Task Manager tab; process sampling runs only while the tab is open."""

    panel_id = PanelId.TASKMGR

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._sort: Optional[SortBy] = None
        self._rows_limit: int = 8
        self._all_apps: list[AppRow] = []
        self._latest_sample: Optional[SystemSample] = None
        self._end: EndState = EndState()
        self._end_procs: tuple[ProcId, ...] = ()
        self._entry_focused: bool = False
        self._clearing: bool = False
        self._stopped: bool = False

        # Background sampler state (active only while tab is open)
        self._sampler_gen: int = 0
        self._stop_event: Optional[threading.Event] = None
        self._sampler_thread: Optional[threading.Thread] = None
        self._icon_map: Optional[dict[str, str]] = None

        # Row cache for flicker-free in-place updates
        self._row_order: list[str] = []
        self._row_map: dict[str, _RowRefs] = {}
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

    # --- Theme & CSS ---

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _read_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        self._rows_limit = max(1, int(cfg.taskmgr.rows))
        if self._sort is None:
            self._sort = cfg.taskmgr.sort

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        find_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        find_active = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        pill_on = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x33)
        btn_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x10)
        btn_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x22)
        cancel_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1A)
        danger_row = Rgba(C_DANGER.r, C_DANGER.g, C_DANGER.b, 0x26)

        css = f"""
        .pq-tm-find {{
            background-color: {find_bg.to_css()};
            border-radius: 10px;
            padding: 0 8px 0 6px;
            min-height: 20px;
        }}
        .pq-tm-find-active {{
            background-color: {find_active.to_css()};
        }}
        .pq-tm-entry {{
            background-color: transparent;
            background-image: none;
            border: none;
            box-shadow: none;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 11px;
            padding: 0;
            min-height: 18px;
        }}
        .pq-tm-sort {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 10px;
            padding: 1px 9px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 18px;
        }}
        .pq-tm-sort:hover {{
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-tm-sort-on {{
            background-color: {pill_on.to_css()};
            color: {theme.accent.to_css()};
        }}
        .pq-tm-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 22px;
            min-height: 18px;
            padding: 0;
        }}
        .pq-tm-icon-btn:hover {{
            background-color: {btn_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-tm-row {{
            border-radius: 7px;
            padding: 1px 4px;
            min-height: 21px;
        }}
        .pq-tm-row-ending {{
            background-color: {danger_row.to_css()};
        }}
        .pq-tm-name {{
            color: {theme.text.to_css()};
            font-size: 12px;
        }}
        .pq-tm-cpu {{
            color: {theme.text.to_css()};
            font-size: 11.5px;
            font-family: monospace;
        }}
        .pq-tm-cpu-hot {{
            color: {C_HOT.to_css()};
            font-size: 11.5px;
            font-family: monospace;
            font-weight: 600;
        }}
        .pq-tm-mem {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-family: monospace;
        }}
        .pq-tm-admin {{
            color: {theme.subtext.to_css()};
            font-size: 9.5px;
            font-weight: 600;
        }}
        .pq-tm-close-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 26px;
            min-height: 18px;
            padding: 0;
        }}
        .pq-tm-close-btn:hover {{
            background-color: {btn_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-tm-danger-btn {{
            background-image: none;
            background-color: {C_DANGER.to_css()};
            color: {C_WHITE.to_css()};
            border: none;
            border-radius: 9px;
            padding: 0 9px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 18px;
        }}
        .pq-tm-cancel-btn {{
            background-image: none;
            background-color: {cancel_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 9px;
            padding: 0 9px;
            font-size: 10.5px;
            font-weight: 600;
            min-height: 18px;
        }}
        .pq-tm-sub {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("taskmgr CSS update failed: %s", exc)

        if hasattr(self, "_tile_cpu"):
            self._tile_cpu.set_accent(theme.accent)
            for tile in self._all_tiles:
                tile.set_theme(theme)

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

        self._root_stack = Gtk.Stack()
        self._root_stack.set_transition_type(Gtk.StackTransitionType.NONE)

        # Loading / missing-dependency view
        self._status_lbl = Gtk.Label(
            label="Install python3-psutil for live stats"
            if psutil is None
            else "Measuring…"
        )
        self._status_lbl.get_style_context().add_class("pq-tm-sub")
        self._status_lbl.set_halign(Gtk.Align.CENTER)
        self._status_lbl.set_valign(Gtk.Align.CENTER)
        self._root_stack.add_named(self._status_lbl, "status")

        # Main view: metric tiles + search/sort header + scrollable rows
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        tiles_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tiles_row.set_homogeneous(True)
        theme = self._theme()
        self._tile_cpu = _MetricTile("CPU", theme.accent, 100.0)
        self._tile_mem = _MetricTile("RAM", C_MEM, 100.0)
        self._tile_gpu = _MetricTile("GPU", C_GPU, 100.0)
        self._tile_npu = _MetricTile("NPU", C_NPU, 100.0)
        self._tile_npu.set_no_show_all(True)
        self._tile_disk = _MetricTile("DISK", C_DISK, RATE_FLOOR)
        self._tile_net = _MetricTile("NET", C_NET, RATE_FLOOR)
        self._all_tiles = (
            self._tile_cpu,
            self._tile_mem,
            self._tile_gpu,
            self._tile_npu,
            self._tile_disk,
            self._tile_net,
        )
        for tile in self._all_tiles:
            tiles_row.pack_start(tile, True, True, 0)

        # Header row: search box left, CPU/Memory sort + open System Monitor right
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        self._find_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._find_box.get_style_context().add_class("pq-tm-find")
        find_icon = Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU)
        find_icon.set_pixel_size(11)
        self._find_entry = Gtk.Entry()
        self._find_entry.set_has_frame(False)
        self._find_entry.set_width_chars(14)
        self._find_entry.set_max_width_chars(20)
        self._find_entry.set_placeholder_text("Find an app")
        self._find_entry.get_style_context().add_class("pq-tm-entry")
        self._find_entry.connect("changed", self._on_find_changed)
        self._find_entry.connect("focus-in-event", self._on_find_focus_in)
        self._find_entry.connect("focus-out-event", self._on_find_focus_out)
        self._find_entry.connect("key-press-event", self._on_find_key_press)
        self._find_box.pack_start(find_icon, False, False, 0)
        self._find_box.pack_start(self._find_entry, True, True, 0)

        self._open_btn = Gtk.Button()
        self._open_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._open_btn.set_focus_on_click(False)
        self._open_btn.get_style_context().add_class("pq-tm-icon-btn")
        self._open_btn.set_tooltip_text("Open System Monitor")
        open_icon = Gtk.Image.new_from_icon_name(
            "utilities-system-monitor-symbolic", Gtk.IconSize.MENU
        )
        open_icon.set_pixel_size(12)
        self._open_btn.set_image(open_icon)
        self._open_btn.connect("clicked", self._on_open_monitor)

        self._mem_sort_btn = Gtk.Button(label="Memory")
        self._mem_sort_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._mem_sort_btn.set_focus_on_click(False)
        self._mem_sort_btn.connect("clicked", self._on_sort_clicked, SortBy.MEMORY)

        self._cpu_sort_btn = Gtk.Button(label="CPU")
        self._cpu_sort_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._cpu_sort_btn.set_focus_on_click(False)
        self._cpu_sort_btn.connect("clicked", self._on_sort_clicked, SortBy.CPU)

        head.pack_start(self._find_box, False, False, 0)
        head.pack_end(self._open_btn, False, False, 0)
        head.pack_end(self._mem_sort_btn, False, False, 0)
        head.pack_end(self._cpu_sort_btn, False, False, 0)

        # Scrollable process rows
        self._find_empty_lbl = Gtk.Label(label="No app matches")
        self._find_empty_lbl.get_style_context().add_class("pq-tm-sub")
        self._find_empty_lbl.set_halign(Gtk.Align.CENTER)
        self._find_empty_lbl.set_margin_top(12)
        self._find_empty_lbl.set_no_show_all(True)

        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._list_scroll = Gtk.ScrolledWindow()
        self._list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_scroll.set_overlay_scrolling(True)
        self._list_scroll.add(self._list_box)

        list_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        list_holder.set_vexpand(True)
        list_holder.pack_start(self._find_empty_lbl, False, False, 0)
        list_holder.pack_start(self._list_scroll, True, True, 0)

        main.pack_start(tiles_row, False, False, 0)
        main.pack_start(head, False, False, 0)
        main.pack_start(list_holder, True, True, 0)
        self._root_stack.add_named(main, "main")

        self._read_cfg()
        self._apply_css()
        self._sync_sort_buttons()
        self._root_stack.show_all()
        self._root_stack.set_visible_child_name("status")
        return self._root_stack

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._read_cfg()
        self._theme_sig = None
        self._apply_css()
        self._sync_sort_buttons()
        if psutil is not None:
            self._start_sampler()

    def on_close(self) -> None:
        super().on_close()
        self._stop_sampler()
        self._release_find_focus()
        if self._widget is not None:
            self._clearing = True
            try:
                self._find_entry.set_text("")
            finally:
                self._clearing = False
        if self._end.kind is not EndStateKind.CLOSING:
            self._end = EndState()
            self._end_procs = ()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._read_cfg()
            self._theme_sig = None
            self._apply_css()
            if self._is_open and self._latest_sample is not None:
                self._refresh_list()

    def holds_open(self) -> bool:
        return self._entry_focused or (
            self._widget is not None and self._find_entry.has_focus()
        )

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_sampler()
        self._row_order.clear()
        self._row_map.clear()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Background sampler (active only while tab is open) ---

    def _start_sampler(self) -> None:
        self._stop_sampler()
        self._sampler_gen += 1
        gen = self._sampler_gen
        stop_event = threading.Event()
        self._stop_event = stop_event
        thread = threading.Thread(
            target=self._sample_loop,
            args=(gen, stop_event),
            name="pillqube-taskmgr",
            daemon=True,
        )
        self._sampler_thread = thread
        thread.start()

    def _stop_sampler(self) -> None:
        self._sampler_gen += 1
        if self._stop_event is not None:
            self._stop_event.set()
            self._stop_event = None
        self._sampler_thread = None

    def _sample_loop(self, gen: int, stop_event: threading.Event) -> None:
        # Settle briefly so flipping quickly past this tab reads nothing.
        if stop_event.wait(SETTLE_DELAY_S):
            return
        icon_map = self._icon_map
        if icon_map is None:
            icon_map = _build_desktop_icon_map()
            self._icon_map = icon_map

        gpu_probe = _GpuProbe()
        proc_cache: dict[int, tuple[float, Any]] = {}
        cpu_count = max(1, psutil.cpu_count(logical=True) or 1)
        my_pid = os.getpid()
        my_uid = os.getuid()

        # Prime baseline CPU, disk, network, and per-process counters.
        try:
            psutil.cpu_percent(interval=None)
        except Exception:  # noqa: BLE001
            pass
        prev_disk = self._safe_disk_io()
        prev_net = self._safe_net_io()
        prev_time = time.monotonic()
        self._prime_processes(proc_cache)

        if stop_event.wait(FIRST_DELTA_S):
            return

        while not stop_event.is_set():
            try:
                now = time.monotonic()
                dt = max(0.05, now - prev_time)
                prev_time = now

                cpu_total = max(0.0, min(100.0, float(psutil.cpu_percent(interval=None))))
                vm = psutil.virtual_memory()
                mem_used = int(vm.total - vm.available)
                mem_total = int(vm.total)

                cur_disk = self._safe_disk_io()
                disk_bps = 0
                if cur_disk is not None and prev_disk is not None:
                    d_bytes = max(
                        0,
                        (cur_disk[0] - prev_disk[0]) + (cur_disk[1] - prev_disk[1]),
                    )
                    disk_bps = int(d_bytes / dt)
                prev_disk = cur_disk

                cur_net = self._safe_net_io()
                net_bps = 0
                if cur_net is not None and prev_net is not None:
                    n_bytes = max(
                        0,
                        (cur_net[0] - prev_net[0]) + (cur_net[1] - prev_net[1]),
                    )
                    net_bps = int(n_bytes / dt)
                prev_net = cur_net

                gpu_pct, gpu_temp = gpu_probe.read()
                npu_pct = _probe_sysfs_npu()
                apps = self._collect_apps(proc_cache, icon_map, cpu_count, my_pid, my_uid)

                sample = SystemSample(
                    cpu=cpu_total,
                    mem_used=mem_used,
                    mem_total=mem_total,
                    gpu=gpu_pct,
                    gpu_temp_c=gpu_temp,
                    npu=npu_pct,
                    disk_bps=disk_bps,
                    net_bps=net_bps,
                    apps=apps,
                    reading=True,
                )
                if stop_event.is_set():
                    return
                GLib.idle_add(self._deliver_sample, gen, sample)
            except Exception as exc:  # noqa: BLE001
                logger.debug("taskmgr sample tick error: %s", exc)
            if stop_event.wait(SAMPLE_INTERVAL_S):
                return

    @staticmethod
    def _safe_disk_io() -> Optional[tuple[int, int]]:
        try:
            io = psutil.disk_io_counters()
            if io is None:
                return None
            return (int(io.read_bytes), int(io.write_bytes))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _safe_net_io() -> Optional[tuple[int, int]]:
        try:
            nics = psutil.net_io_counters(pernic=True)
            if nics:
                sent = 0
                recv = 0
                found_real = False
                for nic_name, io in nics.items():
                    if nic_name == "lo" or nic_name.startswith("veth"):
                        continue
                    sent += int(io.bytes_sent)
                    recv += int(io.bytes_recv)
                    found_real = True
                if found_real:
                    return (sent, recv)
            io_all = psutil.net_io_counters()
            if io_all is None:
                return None
            return (int(io_all.bytes_sent), int(io_all.bytes_recv))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _prime_processes(cache: dict[int, tuple[float, Any]]) -> None:
        for proc in psutil.process_iter():
            try:
                pid = proc.pid
                if pid <= 1:
                    continue
                ct = proc.create_time()
                proc.cpu_percent(interval=None)
                cache[pid] = (ct, proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue

    @staticmethod
    def _read_proc_fields(
        target_proc: Any,
        cpu_count: int,
        *,
        is_new: bool,
    ) -> Optional[tuple[str, str, int, float, int]]:
        with target_proc.oneshot():
            if target_proc.status() == psutil.STATUS_ZOMBIE:
                return None
            if target_proc.ppid() == 2:
                return None
            name = (target_proc.name() or "").strip()
            if not name:
                return None
            try:
                exe = target_proc.exe() or ""
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                exe = ""
            mem_rss = int(target_proc.memory_info().rss)
            if is_new:
                target_proc.cpu_percent(interval=None)
                cpu_val = 0.0
            else:
                cpu_val = float(target_proc.cpu_percent(interval=None)) / float(cpu_count)
            uid_real = target_proc.uids().real
            return (name, exe, mem_rss, cpu_val, uid_real)

    @classmethod
    def _collect_apps(
        cls,
        cache: dict[int, tuple[float, Any]],
        icon_map: dict[str, str],
        cpu_count: int,
        my_pid: int,
        my_uid: int,
    ) -> list[AppRow]:
        seen_pids: set[int] = set()
        groups: dict[str, dict[str, Any]] = {}

        for proc in psutil.process_iter():
            try:
                pid = proc.pid
                if pid <= 1:
                    continue
                ct = proc.create_time()
                cached = cache.get(pid)
                if cached is not None and abs(cached[0] - ct) <= _PROC_CT_EPSILON:
                    fields = cls._read_proc_fields(cached[1], cpu_count, is_new=False)
                else:
                    fields = cls._read_proc_fields(proc, cpu_count, is_new=True)
                    if fields is not None:
                        cache[pid] = (ct, proc)
                if fields is None:
                    continue
                seen_pids.add(pid)
                name, exe, mem_rss, cpu_val, uid_real = fields
                proc_id = ProcId(pid, ct)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue

            exe_base = Path(exe).name if exe else name
            key = exe_base.lower()
            name_low = name.lower()
            is_admin = uid_real != my_uid
            is_protected = (pid == my_pid) or _is_protected_name(name_low, key)

            entry = groups.get(key)
            if entry is None:
                display = _friendly_app_name(exe_base, exe or name)
                icon_str = (
                    icon_map.get(key)
                    or icon_map.get(name_low)
                    or icon_map.get(display.lower())
                )
                groups[key] = {
                    "display": display,
                    "exe_name": exe_base,
                    "icon_str": icon_str,
                    "procs": [proc_id],
                    "cpu": cpu_val,
                    "mem": mem_rss,
                    "protected": is_protected,
                    "admin": is_admin,
                }
            else:
                entry["procs"].append(proc_id)
                entry["cpu"] += cpu_val
                entry["mem"] += mem_rss
                entry["protected"] = entry["protected"] or is_protected
                entry["admin"] = entry["admin"] and is_admin

        # Prune exited processes from cache so memory never grows.
        stale = [pid_key for pid_key in cache if pid_key not in seen_pids]
        for pid_key in stale:
            cache.pop(pid_key, None)

        rows: list[AppRow] = []
        for key, data in groups.items():
            rows.append(
                AppRow(
                    key=key,
                    display=data["display"],
                    exe_name=data["exe_name"],
                    icon_str=data["icon_str"],
                    procs=tuple(data["procs"]),
                    cpu=max(0.0, min(100.0, data["cpu"])),
                    mem=max(0, data["mem"]),
                    protected=bool(data["protected"]),
                    admin=bool(data["admin"]),
                )
            )
        return rows

    def _deliver_sample(self, gen: int, sample: SystemSample) -> bool:
        if self._stopped or not self._is_open or gen != self._sampler_gen:
            return False

        self._latest_sample = sample
        self._all_apps = sample.apps
        self._advance_end()
        if self._widget is None:
            return False

        self._root_stack.set_visible_child_name("main")
        if sample.reading:
            self._tile_cpu.record(f"{sample.cpu:.0f}%", sample.cpu, push=True)
            mem_pct = (
                (sample.mem_used * 100.0 / float(sample.mem_total))
                if sample.mem_total > 0
                else 0.0
            )
            self._tile_mem.record(f"{round(mem_pct)}%", mem_pct, push=True)
            if sample.gpu is not None and sample.gpu_temp_c is not None:
                gpu_text = f"{sample.gpu:.0f}% {sample.gpu_temp_c}°"
            elif sample.gpu is not None:
                gpu_text = f"{sample.gpu:.0f}%"
            elif sample.gpu_temp_c is not None:
                gpu_text = f"{sample.gpu_temp_c}°"
            else:
                gpu_text = "—"
            self._tile_gpu.record(
                gpu_text,
                sample.gpu if sample.gpu is not None else 0.0,
                push=(sample.gpu is not None),
            )
            if sample.npu is not None:
                self._tile_npu.show()
                self._tile_npu.record(f"{sample.npu:.0f}%", sample.npu, push=True)
            else:
                self._tile_npu.hide()
            self._tile_disk.record(fmt_rate(sample.disk_bps), float(sample.disk_bps), push=True)
            self._tile_net.record(fmt_rate(sample.net_bps), float(sample.net_bps), push=True)

        self._refresh_list()
        return False

    # --- End-task state progression ---

    def _advance_end(self) -> None:
        if self._end.kind is EndStateKind.IDLE:
            return
        if not self._end_procs or not _any_alive(self._end_procs):
            self._end = EndState()
            self._end_procs = ()
            return
        if (
            self._end.kind is EndStateKind.CLOSING
            and (_now_ms() - self._end.started_ms) >= FORCE_AFTER_MS
        ):
            self._end = EndState(EndStateKind.OFFER_FORCE, self._end.key, self._end.started_ms)

    # --- List rendering (in-place updates prevent dropped clicks) ---

    def _sync_sort_buttons(self) -> None:
        if self._widget is None:
            return
        active_sort = self._sort or SortBy.CPU
        cpu_ctx = self._cpu_sort_btn.get_style_context()
        mem_ctx = self._mem_sort_btn.get_style_context()
        cpu_ctx.add_class("pq-tm-sort")
        mem_ctx.add_class("pq-tm-sort")
        if active_sort is SortBy.CPU:
            cpu_ctx.add_class("pq-tm-sort-on")
            mem_ctx.remove_class("pq-tm-sort-on")
        else:
            mem_ctx.add_class("pq-tm-sort-on")
            cpu_ctx.remove_class("pq-tm-sort-on")

    def _refresh_list(self) -> None:
        if self._widget is None:
            return
        query = self._find_entry.get_text()
        sort_by = self._sort or SortBy.CPU
        shown = filter_and_sort_apps(self._all_apps, sort_by, query, self._rows_limit)

        if not shown:
            self._row_order.clear()
            self._row_map.clear()
            _clear_children(self._list_box)
            if query.strip():
                self._list_scroll.hide()
                self._find_empty_lbl.show()
            else:
                self._find_empty_lbl.hide()
                self._list_scroll.show()
            return

        self._find_empty_lbl.hide()
        self._list_scroll.show()

        new_order = [row.key for row in shown]
        if new_order != self._row_order:
            self._row_order = new_order
            self._row_map.clear()
            _clear_children(self._list_box)
            for row in shown:
                refs = self._build_row(row)
                self._row_map[row.key] = refs
                self._list_box.pack_start(refs.box, False, False, 0)
            self._list_box.show_all()
            return

        for row in shown:
            refs = self._row_map.get(row.key)
            if refs is None:
                continue
            refs.cpu_lbl.set_text(f"{row.cpu:.1f}%")
            cpu_ctx = refs.cpu_lbl.get_style_context()
            if row.cpu >= 50.0:
                cpu_ctx.remove_class("pq-tm-cpu")
                cpu_ctx.add_class("pq-tm-cpu-hot")
            else:
                cpu_ctx.remove_class("pq-tm-cpu-hot")
                cpu_ctx.add_class("pq-tm-cpu")
            refs.mem_lbl.set_text(fmt_mem(row.mem))

            target_key = end_target(self._end)
            is_ending = target_key == row.key
            new_sig = (
                self._end.kind if is_ending else EndStateKind.IDLE,
                row.protected,
                row.admin,
            )
            if new_sig != refs.action_sig:
                refs.action_sig = new_sig
                self._populate_row_controls(refs, row, is_ending)

    def _build_row(self, row: AppRow) -> _RowRefs:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.get_style_context().add_class("pq-tm-row")

        icon_widget = self._make_icon_widget(row.icon_str)
        name_lbl = Gtk.Label(label=row.display)
        name_lbl.get_style_context().add_class("pq-tm-name")
        name_lbl.set_xalign(0.0)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_hexpand(True)

        cpu_lbl = Gtk.Label(label=f"{row.cpu:.1f}%")
        cpu_lbl.set_xalign(1.0)
        cpu_lbl.set_size_request(46, -1)
        cpu_lbl.get_style_context().add_class(
            "pq-tm-cpu-hot" if row.cpu >= 50.0 else "pq-tm-cpu"
        )

        mem_lbl = Gtk.Label(label=fmt_mem(row.mem))
        mem_lbl.set_xalign(1.0)
        mem_lbl.set_size_request(62, -1)
        mem_lbl.get_style_context().add_class("pq-tm-mem")

        action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        action_box.set_valign(Gtk.Align.CENTER)

        box.pack_start(icon_widget, False, False, 0)
        box.pack_start(name_lbl, True, True, 0)
        box.pack_start(cpu_lbl, False, False, 0)
        box.pack_start(mem_lbl, False, False, 0)
        box.pack_end(action_box, False, False, 0)

        is_ending = end_target(self._end) == row.key
        sig = (
            self._end.kind if is_ending else EndStateKind.IDLE,
            row.protected,
            row.admin,
        )
        refs = _RowRefs(
            box=box,
            cpu_lbl=cpu_lbl,
            mem_lbl=mem_lbl,
            action_box=action_box,
            action_sig=sig,
        )
        self._populate_row_controls(refs, row, is_ending)
        return refs

    def _populate_row_controls(
        self,
        refs: _RowRefs,
        row: AppRow,
        is_ending: bool,
    ) -> None:
        _clear_children(refs.action_box)

        row_ctx = refs.box.get_style_context()
        if is_ending:
            row_ctx.add_class("pq-tm-row-ending")
            refs.cpu_lbl.hide()
            refs.mem_lbl.hide()

            if self._end.kind is EndStateKind.CONFIRM:
                end_btn = Gtk.Button(label="End")
                end_btn.set_relief(Gtk.ReliefStyle.NONE)
                end_btn.set_focus_on_click(False)
                end_btn.get_style_context().add_class("pq-tm-danger-btn")
                end_btn.connect("clicked", self._on_confirm_end)
                refs.action_box.pack_start(end_btn, False, False, 0)
            elif self._end.kind is EndStateKind.OFFER_FORCE:
                force_btn = Gtk.Button(label="Force end")
                force_btn.set_relief(Gtk.ReliefStyle.NONE)
                force_btn.set_focus_on_click(False)
                force_btn.get_style_context().add_class("pq-tm-danger-btn")
                force_btn.connect("clicked", self._on_force_end)
                refs.action_box.pack_start(force_btn, False, False, 0)
            else:
                closing_lbl = Gtk.Label(label="Closing…")
                closing_lbl.get_style_context().add_class("pq-tm-admin")
                refs.action_box.pack_start(closing_lbl, False, False, 4)

            cancel_btn = Gtk.Button(label="Cancel")
            cancel_btn.set_relief(Gtk.ReliefStyle.NONE)
            cancel_btn.set_focus_on_click(False)
            cancel_btn.get_style_context().add_class("pq-tm-cancel-btn")
            cancel_btn.connect("clicked", self._on_cancel_end)
            refs.action_box.pack_start(cancel_btn, False, False, 0)
            refs.action_box.show_all()
            return

        row_ctx.remove_class("pq-tm-row-ending")
        refs.cpu_lbl.show()
        refs.mem_lbl.show()

        if row.admin:
            adm = Gtk.Label(label="admin")
            adm.get_style_context().add_class("pq-tm-admin")
            adm.set_size_request(34, -1)
            refs.action_box.pack_start(adm, False, False, 0)
        elif not row.protected:
            close_btn = Gtk.Button()
            close_btn.set_relief(Gtk.ReliefStyle.NONE)
            close_btn.set_focus_on_click(False)
            close_btn.get_style_context().add_class("pq-tm-close-btn")
            close_btn.set_tooltip_text(f"End {row.display}")
            icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
            icon.set_pixel_size(11)
            close_btn.set_image(icon)
            close_btn.connect("clicked", self._on_request_end, row.key)
            refs.action_box.pack_start(close_btn, False, False, 0)
        else:
            spacer = Gtk.Box()
            spacer.set_size_request(26, -1)
            refs.action_box.pack_start(spacer, False, False, 0)

        refs.action_box.show_all()

    @staticmethod
    def _make_icon_widget(icon_str: Optional[str]) -> Gtk.Image:
        if icon_str:
            try:
                gicon = Gio.Icon.new_for_string(icon_str)
                img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.MENU)
                img.set_pixel_size(16)
                return img
            except GLib.Error:
                pass
        img = Gtk.Image.new_from_icon_name(
            "application-x-executable-symbolic", Gtk.IconSize.MENU
        )
        img.set_pixel_size(16)
        return img

    def _release_find_focus(self) -> None:
        self._entry_focused = False
        if self._widget is None:
            return
        self._find_box.get_style_context().remove_class("pq-tm-find-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._find_entry.has_focus():
            toplevel.set_focus(None)

    # --- UI callbacks ---

    def _on_sort_clicked(self, _button: Gtk.Button, sort_by: SortBy) -> None:
        self._sort = sort_by
        self._sync_sort_buttons()
        self._refresh_list()

    def _on_open_monitor(self, _button: Gtk.Button) -> None:
        _open_system_monitor()
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _on_find_changed(self, _entry: Gtk.Entry) -> None:
        if self._clearing:
            return
        adj = self._list_scroll.get_vadjustment()
        if adj is not None:
            adj.set_value(0.0)
        # Re-filter immediately from cached rows without stepping sparklines.
        self._refresh_list()

    def _on_find_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = True
        self._find_box.get_style_context().add_class("pq-tm-find-active")
        return False

    def _on_find_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._entry_focused = False
        self._find_box.get_style_context().remove_class("pq-tm-find-active")
        return False

    def _on_find_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            if self._find_entry.get_text():
                self._find_entry.set_text("")
            else:
                self._release_find_focus()
            return True
        return False

    def _on_request_end(self, _button: Gtk.Button, key: str) -> None:
        target = next((r for r in self._all_apps if r.key == key), None)
        if target is None or target.protected or target.admin:
            return
        killable = _filter_killable_procs(target.procs)
        if not killable:
            return
        self._end_procs = killable
        self._end = EndState(EndStateKind.CONFIRM, key, _now_ms())
        self._refresh_list()

    def _on_confirm_end(self, _button: Gtk.Button) -> None:
        if self._end.kind is not EndStateKind.CONFIRM:
            return
        now = _now_ms()
        procs = self._end_procs
        sent = _signal_procs(procs, signal.SIGTERM)
        if sent == 0:
            if _any_alive(procs):
                self._end = EndState(EndStateKind.OFFER_FORCE, self._end.key, now)
            else:
                self._end = EndState()
                self._end_procs = ()
        else:
            self._end = EndState(EndStateKind.CLOSING, self._end.key, now)
        self._refresh_list()

    def _on_force_end(self, _button: Gtk.Button) -> None:
        if self._end.kind is not EndStateKind.OFFER_FORCE:
            return
        procs = self._end_procs
        sent = _signal_procs(procs, signal.SIGKILL)
        if sent == 0 and not _any_alive(procs):
            self._end = EndState()
            self._end_procs = ()
        else:
            self._end = EndState(EndStateKind.CLOSING, self._end.key, _now_ms())
        self._refresh_list()

    def _on_cancel_end(self, _button: Gtk.Button) -> None:
        self._end = EndState()
        self._end_procs = ()
        self._refresh_list()
