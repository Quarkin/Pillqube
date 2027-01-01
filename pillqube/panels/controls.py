"""Quick Controls panel: audio, brightness, radios, tiles, and detail pages for Pillqube."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from pillqube.core import config as config_mod
from pillqube.core.config import Rgba
from pillqube.core.constants import PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Timing & layout constants
TILES_PER_PAGE = 6
SEND_EVERY_MS = 33
POLL_INTERVAL_S = 2.0
SETTLE_DELAY_S = 0.35
BT_SLOW_SECONDS = 8.0
CMD_TIMEOUT_S = 3.0
SCAN_TIMEOUT_S = 8.0

ON_ICON = Rgba(0x10, 0x10, 0x12, 0xFF)
DANGER = Rgba(0xFF, 0x45, 0x3A, 0xFF)
CHARGING_DARK = Rgba(0x34, 0xC7, 0x59, 0xFF)
CHARGING_LIGHT = Rgba(0x24, 0x8A, 0x3D, 0xFF)

# Regex safety guards for subprocess arguments and output parsing
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x01\x02\r]")
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")
_SAFE_IFACE_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_SAFE_OUTPUT_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_SAFE_SINK_ID_RE = re.compile(r"^\d+$")
_SAFE_DEVICE_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")

_DEFAULT_NIGHT_TEMP_K = 4200
_X11_BRIGHTNESS_MIN = 0.20  # Keep software dimming above pitch-black

# GSettings schema/key candidates for Linux Mint Cinnamon (with GNOME/MATE fallbacks)
_MAGNIFIER_KEYS: tuple[tuple[str, str], ...] = (
    ("org.cinnamon.desktop.a11y.applications", "screen-magnifier-enabled"),
    ("org.gnome.desktop.a11y.applications", "screen-magnifier-enabled"),
)
_STICKY_KEYS: tuple[tuple[str, str], ...] = (
    ("org.cinnamon.desktop.a11y.keyboard", "stickykeys-enable"),
    ("org.gnome.desktop.a11y.keyboard", "stickykeys-enable"),
)
_SLOW_KEYS: tuple[tuple[str, str], ...] = (
    ("org.cinnamon.desktop.a11y.keyboard", "slowkeys-enable"),
    ("org.gnome.desktop.a11y.keyboard", "slowkeys-enable"),
)
_BOUNCE_KEYS: tuple[tuple[str, str], ...] = (
    ("org.cinnamon.desktop.a11y.keyboard", "bouncekeys-enable"),
    ("org.gnome.desktop.a11y.keyboard", "bouncekeys-enable"),
)
_NIGHT_LIGHT_KEYS: tuple[tuple[str, str], ...] = (
    ("org.cinnamon.settings-daemon.plugins.color", "night-light-enabled"),
    ("org.cinnamon.settings-daemon.plugins.color", "nightlight-enabled"),
    ("org.gnome.settings-daemon.plugins.color", "night-light-enabled"),
    ("org.mate.settings-daemon.plugins.color", "night-light-enabled"),
)

_gsettings_cache_lock = threading.Lock()
_gsettings_key_cache: dict[tuple[tuple[str, str], ...], Optional[tuple[str, str]]] = {}


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


# --- Domain types ---


class SliderKind(str, Enum):
    VOLUME = "volume"
    BRIGHTNESS = "brightness"
    APP = "app"


@dataclass(frozen=True)
class SliderRef:
    kind: SliderKind
    app_key: str = ""


class TileId(str, Enum):
    WIFI = "wifi"
    BLUETOOTH = "bluetooth"
    AIRPLANE = "airplane"
    ACCESSIBILITY = "accessibility"
    ENERGY_SAVER = "energy_saver"
    LIVE_CAPTIONS = "live_captions"
    NIGHT_LIGHT = "night_light"
    HOTSPOT = "hotspot"
    NEARBY = "nearby"
    CAST = "cast"
    PROJECT = "project"
    MIC = "mic"


class DetailKind(str, Enum):
    WIFI = "wifi"
    BLUETOOTH = "bluetooth"
    ACCESSIBILITY = "accessibility"
    PROJECT = "project"
    CAST = "cast"


class TileState(str, Enum):
    ON = "on"
    OFF = "off"
    MISSING = "missing"


class TileKind(str, Enum):
    SWITCH = "switch"
    SPLIT = "split"
    OPEN = "open"


class AccessItem(str, Enum):
    MAGNIFIER = "magnifier"
    SCREEN_READER = "screen_reader"
    STICKY_KEYS = "sticky_keys"
    SLOW_KEYS = "slow_keys"
    BOUNCE_KEYS = "bounce_keys"


class ProjectMode(str, Enum):
    PC_ONLY = "pc_only"
    DUPLICATE = "duplicate"
    EXTEND = "extend"
    SECOND_ONLY = "second_only"

    @property
    def label(self) -> str:
        return {
            ProjectMode.PC_ONLY: "PC screen only",
            ProjectMode.DUPLICATE: "Duplicate",
            ProjectMode.EXTEND: "Extend",
            ProjectMode.SECOND_ONLY: "Second screen only",
        }[self]


@dataclass(frozen=True)
class OutputDevice:
    id: str
    name: str
    default: bool = False


@dataclass(frozen=True)
class AppAudio:
    key: str  # numeric sink-input id
    name: str
    level: float
    muted: bool


@dataclass(frozen=True)
class BrightnessScreen:
    id: str
    label: str
    backend: str  # "backlight" or "xrandr"
    level: float


@dataclass(frozen=True)
class WifiNet:
    ssid: str
    bars: int
    secure: bool
    connected: bool
    iface: str = ""


@dataclass(frozen=True)
class BtDevice:
    address: str
    name: str
    connected: bool
    audio: bool
    battery: Optional[int] = None


@dataclass(frozen=True)
class AccessState:
    magnifier: Optional[bool] = None
    screen_reader: Optional[bool] = None
    sticky_keys: Optional[bool] = None
    slow_keys: Optional[bool] = None
    bounce_keys: Optional[bool] = None


@dataclass(frozen=True)
class TileSpec:
    id: TileId
    icon_name: str
    label: str
    state: TileState
    kind: TileKind
    suffix: Optional[str] = None


@dataclass
class ControlsState:
    gen: int = 0
    volume: Optional[tuple[float, bool]] = None
    mic_muted: Optional[bool] = None
    outputs: list[OutputDevice] = field(default_factory=list)
    apps: list[AppAudio] = field(default_factory=list)
    brightness: Optional[float] = None
    screen_label: Optional[str] = None
    screen_index: int = 0
    screens: list[BrightnessScreen] = field(default_factory=list)
    battery: Optional[tuple[int, bool]] = None  # (percent, charging)
    wifi: Optional[bool] = None
    wifi_name: Optional[str] = None
    wifi_iface: Optional[str] = None
    networks: list[WifiNet] = field(default_factory=list)
    bluetooth: Optional[bool] = None
    bt_connected: Optional[tuple[str, Optional[int]]] = None  # (name, battery%)
    bt_devices: list[BtDevice] = field(default_factory=list)
    airplane: Optional[bool] = None
    energy_saver: Optional[bool] = None
    night_light: Optional[bool] = None
    hotspot: Optional[bool] = None
    nearby: Optional[bool] = None
    live_captions: Optional[bool] = None
    access: AccessState = field(default_factory=AccessState)
    project: Optional[ProjectMode] = None
    display_outputs: list[str] = field(default_factory=list)
    list_ready: bool = False
    list_slow: bool = False
    error: Optional[str] = None


# --- Pure helpers ---


def should_send(last_ms: Optional[int], now_ms: int, done: bool) -> bool:
    """Throttle slider writes to ~30 Hz while dragging; always send on release."""
    return done or last_ms is None or (now_ms - last_ms) >= SEND_EVERY_MS


def merged(
    incoming: ControlsState,
    dragging: Optional[tuple[SliderRef, float]],
) -> ControlsState:
    """Overlay the actively dragged slider value onto incoming polled state."""
    if dragging is None:
        return incoming
    ref, val = dragging
    if ref.kind is SliderKind.VOLUME and incoming.volume is not None:
        incoming.volume = (val, incoming.volume[1] and val <= 0.0)
    elif ref.kind is SliderKind.BRIGHTNESS and incoming.brightness is not None:
        incoming.brightness = val
    elif ref.kind is SliderKind.APP and ref.app_key:
        for idx, app in enumerate(incoming.apps):
            if app.key == ref.app_key:
                incoming.apps[idx] = replace(
                    app,
                    level=val,
                    muted=(app.muted and val <= 0.0),
                )
                break
    return incoming


def _bool_state(value: Optional[bool]) -> TileState:
    if value is True:
        return TileState.ON
    if value is False:
        return TileState.OFF
    return TileState.MISSING


def volume_icon_name(level: float, muted: bool) -> str:
    if muted or level <= 0.0:
        return "audio-volume-muted-symbolic"
    if level < 0.34:
        return "audio-volume-low-symbolic"
    if level < 0.67:
        return "audio-volume-medium-symbolic"
    return "audio-volume-high-symbolic"


def battery_icon_name(pct: int, charging: bool) -> str:
    suffix = "-charging-symbolic" if charging else "-symbolic"
    if pct >= 95:
        return f"battery-full{suffix}"
    if pct >= 60:
        return f"battery-good{suffix}"
    if pct >= 30:
        return f"battery-low{suffix}"
    if pct >= 10:
        return f"battery-caution{suffix}"
    return f"battery-empty{suffix}"


def battery_colour(charging: bool, theme: config_mod.Theme) -> Rgba:
    if not charging:
        return theme.text
    lum = 0.299 * theme.text.r + 0.587 * theme.text.g + 0.114 * theme.text.b
    return CHARGING_LIGHT if lum < 128.0 else CHARGING_DARK


def wifi_icon_name(bars: int, _secure: bool) -> str:
    clamped = max(0, min(4, int(bars)))
    if clamped == 0:
        return "network-wireless-signal-none-symbolic"
    if clamped == 1:
        return "network-wireless-signal-weak-symbolic"
    if clamped == 2:
        return "network-wireless-signal-ok-symbolic"
    if clamped == 3:
        return "network-wireless-signal-good-symbolic"
    return "network-wireless-signal-excellent-symbolic"


def _bt_tile_label(
    enabled: Optional[bool],
    connected: Optional[tuple[str, Optional[int]]],
) -> tuple[str, Optional[str]]:
    if enabled is True and connected is not None:
        name, pct = connected
        if name:
            return (name, f" {pct}%" if pct is not None else None)
    return ("Bluetooth", None)


def build_tiles(st: ControlsState) -> list[TileSpec]:
    """Build quick control tiles and place available controls before missing ones."""
    wifi_label = st.wifi_name if (st.wifi is True and st.wifi_name) else "Wi-Fi"
    bt_label, bt_suffix = _bt_tile_label(st.bluetooth, st.bt_connected)
    mic_state = _bool_state(None if st.mic_muted is None else (not st.mic_muted))
    mic_icon = (
        "microphone-sensitivity-muted-symbolic"
        if st.mic_muted is True
        else "audio-input-microphone-symbolic"
    )
    has_access = any(
        val is not None
        for val in (
            st.access.magnifier,
            st.access.screen_reader,
            st.access.sticky_keys,
            st.access.slow_keys,
            st.access.bounce_keys,
        )
    )
    has_project = len(st.display_outputs) >= 2

    all_tiles = [
        TileSpec(
            TileId.WIFI,
            "network-wireless-symbolic",
            wifi_label,
            _bool_state(st.wifi),
            TileKind.SPLIT,
        ),
        TileSpec(
            TileId.BLUETOOTH,
            "bluetooth-active-symbolic",
            bt_label,
            _bool_state(st.bluetooth),
            TileKind.SPLIT,
            suffix=bt_suffix,
        ),
        TileSpec(
            TileId.AIRPLANE,
            "airplane-mode-symbolic",
            "Airplane mode",
            _bool_state(st.airplane),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.ACCESSIBILITY,
            "preferences-desktop-accessibility-symbolic",
            "Accessibility",
            TileState.OFF if has_access else TileState.MISSING,
            TileKind.OPEN,
        ),
        TileSpec(
            TileId.ENERGY_SAVER,
            "power-profile-power-saver-symbolic",
            "Energy saver",
            _bool_state(st.energy_saver),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.NIGHT_LIGHT,
            "night-light-symbolic",
            "Night light",
            _bool_state(st.night_light),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.MIC,
            mic_icon,
            "Microphone",
            mic_state,
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.PROJECT,
            "video-display-symbolic",
            "Project",
            TileState.OFF if has_project else TileState.MISSING,
            TileKind.OPEN,
        ),
        TileSpec(
            TileId.HOTSPOT,
            "network-wireless-hotspot-symbolic",
            "Hotspot",
            _bool_state(st.hotspot),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.LIVE_CAPTIONS,
            "media-view-subtitles-symbolic",
            "Live captions",
            _bool_state(st.live_captions),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.NEARBY,
            "emblem-shared-symbolic",
            "Nearby sharing",
            _bool_state(st.nearby),
            TileKind.SWITCH,
        ),
        TileSpec(
            TileId.CAST,
            "video-x-generic-symbolic",
            "Cast",
            TileState.MISSING,
            TileKind.OPEN,
        ),
    ]
    # Stable sort keeps original order while moving missing controls to page 2.
    all_tiles.sort(key=lambda t: t.state is TileState.MISSING)
    return all_tiles


def detail_kind_of(tile_id: TileId) -> Optional[DetailKind]:
    return {
        TileId.WIFI: DetailKind.WIFI,
        TileId.BLUETOOTH: DetailKind.BLUETOOTH,
        TileId.ACCESSIBILITY: DetailKind.ACCESSIBILITY,
        TileId.PROJECT: DetailKind.PROJECT,
        TileId.CAST: DetailKind.CAST,
    }.get(tile_id)


def _detail_title(kind: DetailKind) -> str:
    return {
        DetailKind.WIFI: "Wi-Fi",
        DetailKind.BLUETOOTH: "Bluetooth",
        DetailKind.ACCESSIBILITY: "Accessibility",
        DetailKind.PROJECT: "Project",
        DetailKind.CAST: "Cast",
    }[kind]


def _detail_settings_link(kind: DetailKind) -> tuple[str, str]:
    return {
        DetailKind.WIFI: ("More Wi-Fi settings", "network"),
        DetailKind.BLUETOOTH: ("More Bluetooth settings", "bluetooth"),
        DetailKind.ACCESSIBILITY: ("More accessibility settings", "universal-access"),
        DetailKind.PROJECT: ("More display settings", "display"),
        DetailKind.CAST: ("More display settings", "display"),
    }[kind]


def _detail_empty_text(kind: DetailKind, st: ControlsState) -> str:
    if kind is DetailKind.BLUETOOTH and st.list_slow:
        return "Bluetooth devices are taking a while to appear. Check Bluetooth settings if it stays empty."
    if not st.list_ready and kind in (DetailKind.WIFI, DetailKind.BLUETOOTH):
        return "Looking…"
    if kind is DetailKind.WIFI:
        return "Wi-Fi is off" if st.wifi is False else "No networks found"
    if kind is DetailKind.BLUETOOTH:
        return "Bluetooth is off" if st.bluetooth is False else "No paired devices"
    if kind is DetailKind.CAST:
        return "Wireless casting is not available here"
    return "Not available"


def _split_nmcli_terse(line: str) -> list[str]:
    """Split a colon-delimited ``nmcli -t`` line while respecting backslash escapes."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    fields.append("".join(buf))
    return fields


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _format_percent(level: float) -> str:
    return f"{round(_clamp(level, 0.0, 1.0) * 100)}%"


def _percent_to_bars(signal_pct: int) -> int:
    if signal_pct >= 80:
        return 4
    if signal_pct >= 60:
        return 3
    if signal_pct >= 40:
        return 2
    if signal_pct >= 20:
        return 1
    return 0


# --- Subprocess & system probe helpers ---


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd_status(
    args: list[str],
    timeout: float = CMD_TIMEOUT_S,
) -> tuple[bool, str, bool]:
    """Return ``(ok, stdout, timed_out)``."""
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
    except subprocess.TimeoutExpired:
        return (False, "", True)
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return (False, "", False)
    return (proc.returncode == 0, proc.stdout, False)


def _run_cmd(
    args: list[str],
    timeout: float = CMD_TIMEOUT_S,
) -> tuple[bool, str]:
    ok, out, _timed_out = _run_cmd_status(args, timeout=timeout)
    return (ok, out)


def _open_system_settings(page: str = "") -> None:
    """Open Linux Mint Cinnamon Settings, falling back to other desktop settings apps."""
    if shutil.which("cinnamon-settings"):
        cmd = ["cinnamon-settings"]
        if page:
            cmd.append(page)
    elif shutil.which("gnome-control-center"):
        gnome_map = {
            "network": "wifi",
            "bluetooth": "bluetooth",
            "universal-access": "universal-access",
            "accessibility": "universal-access",
            "display": "display",
            "sound": "sound",
            "power": "power",
        }
        cmd = ["gnome-control-center"]
        if page in gnome_map:
            cmd.append(gnome_map[page])
    elif shutil.which("xfce4-settings-manager"):
        cmd = ["xfce4-settings-manager"]
    else:
        return

    try:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.debug("could not open system settings: %s", exc)


# --- Audio (pactl) ---


def _probe_audio() -> tuple[
    Optional[tuple[float, bool]],
    Optional[bool],
    list[OutputDevice],
    list[AppAudio],
]:
    if not shutil.which("pactl"):
        return (None, None, [], [])

    volume: Optional[tuple[float, bool]] = None
    ok_v, vol_out = _run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    ok_m, mute_out = _run_cmd(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if ok_v:
        match = re.search(r"(\d+)%", vol_out)
        if match:
            level = _clamp(int(match.group(1)) / 100.0, 0.0, 1.0)
            muted = ok_m and ("yes" in mute_out.lower())
            volume = (level, muted)

    mic_muted: Optional[bool] = None
    ok_ds, def_src = _run_cmd(["pactl", "get-default-source"])
    src_name = def_src.strip() if ok_ds else ""
    if src_name and not src_name.endswith(".monitor"):
        ok_sm, sm_out = _run_cmd(["pactl", "get-source-mute", "@DEFAULT_SOURCE@"])
        if ok_sm:
            mic_muted = "yes" in sm_out.lower()

    outputs: list[OutputDevice] = []
    ok_def_sink, def_sink_raw = _run_cmd(["pactl", "get-default-sink"])
    default_sink = def_sink_raw.strip() if ok_def_sink else ""
    ok_sinks, sinks_raw = _run_cmd(["pactl", "list", "sinks"])
    if ok_sinks:
        cur_name = ""
        cur_desc = ""

        def _flush_sink() -> None:
            if cur_name:
                outputs.append(
                    OutputDevice(
                        id=cur_name,
                        name=cur_desc or cur_name,
                        default=(cur_name == default_sink),
                    )
                )

        for raw_line in sinks_raw.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("Sink #"):
                _flush_sink()
                cur_name = ""
                cur_desc = ""
            elif stripped.startswith("Name:"):
                cur_name = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("Description:"):
                cur_desc = stripped.split(":", 1)[1].strip()
        _flush_sink()

    apps: list[AppAudio] = []
    ok_apps, apps_raw = _run_cmd(["pactl", "list", "sink-inputs"])
    if ok_apps:
        cur_id = ""
        cur_name = ""
        cur_bin = ""
        cur_level: Optional[float] = None
        cur_muted = False

        def _flush_app() -> None:
            if cur_id and cur_level is not None:
                label = cur_name or cur_bin or f"App #{cur_id}"
                apps.append(AppAudio(cur_id, label, cur_level, cur_muted))

        for raw_line in apps_raw.splitlines():
            stripped = raw_line.strip()
            m_id = re.match(r"^Sink Input #(\d+)$", stripped)
            if m_id:
                _flush_app()
                cur_id = m_id.group(1)
                cur_name = ""
                cur_bin = ""
                cur_level = None
                cur_muted = False
            elif not cur_id:
                continue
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
        _flush_app()

    return (volume, mic_muted, outputs, apps)


def _set_volume(level: float) -> None:
    if not shutil.which("pactl"):
        return
    pct = max(0, min(100, round(_clamp(level, 0.0, 1.0) * 100)))
    _run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"])
    if pct > 0:
        _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])


def _set_speaker_mute(muted: bool) -> None:
    if shutil.which("pactl"):
        _run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if muted else "0"])


def _set_mic_mute(muted: bool) -> None:
    if shutil.which("pactl"):
        _run_cmd(["pactl", "set-source-mute", "@DEFAULT_SOURCE@", "1" if muted else "0"])


def _set_output_device(sink_name: str) -> None:
    if (
        shutil.which("pactl")
        and _SAFE_DEVICE_RE.fullmatch(sink_name)
        and not sink_name.startswith("-")
    ):
        _run_cmd(["pactl", "set-default-sink", sink_name])


def _set_app_volume(sink_input_id: str, level: float) -> None:
    if shutil.which("pactl") and _SAFE_SINK_ID_RE.fullmatch(sink_input_id):
        pct = max(0, min(100, round(_clamp(level, 0.0, 1.0) * 100)))
        _run_cmd(["pactl", "set-sink-input-volume", sink_input_id, f"{pct}%"])
        if pct > 0:
            _run_cmd(["pactl", "set-sink-input-mute", sink_input_id, "0"])


def _set_app_mute(sink_input_id: str, muted: bool) -> None:
    if shutil.which("pactl") and _SAFE_SINK_ID_RE.fullmatch(sink_input_id):
        _run_cmd(["pactl", "set-sink-input-mute", sink_input_id, "1" if muted else "0"])


# --- Battery (/sys/class/power_supply) ---


def _probe_battery() -> Optional[tuple[int, bool]]:
    base = Path("/sys/class/power_supply")
    if not base.is_dir():
        return None
    try:
        entries = sorted(p for p in base.iterdir() if p.name.startswith("BAT"))
    except OSError:
        return None
    for bat in entries:
        try:
            cap_text = (bat / "capacity").read_text(encoding="ascii").strip()
            pct = max(0, min(100, int(cap_text)))
            status_text = (bat / "status").read_text(encoding="ascii").strip().lower()
            charging = status_text == "charging"
            return (pct, charging)
        except (OSError, ValueError):
            continue
    return None


# --- Brightness & Display layout (brightnessctl + xrandr) ---


def _probe_backlight_screens() -> list[BrightnessScreen]:
    screens: list[BrightnessScreen] = []
    if not shutil.which("brightnessctl"):
        return screens
    base = Path("/sys/class/backlight")
    if not base.is_dir():
        return screens
    try:
        devices = sorted(p for p in base.iterdir() if p.is_dir())
    except OSError:
        return screens
    for dev in devices:
        try:
            cur = float((dev / "brightness").read_text(encoding="ascii").strip())
            max_b = float((dev / "max_brightness").read_text(encoding="ascii").strip())
            if max_b <= 0:
                continue
            level = _clamp(cur / max_b, 0.0, 1.0)
            label = "Built-in screen" if not screens else f"Backlight {len(screens) + 1}"
            screens.append(BrightnessScreen(dev.name, label, "backlight", level))
        except (OSError, ValueError):
            continue
    return screens


def _probe_xrandr_displays() -> tuple[list[str], list[BrightnessScreen], Optional[ProjectMode]]:
    if not shutil.which("xrandr"):
        return ([], [], None)
    ok, out = _run_cmd(["xrandr", "--verbose"])
    if not ok:
        return ([], [], None)

    connected: list[str] = []
    active: list[tuple[str, str]] = []
    xrandr_screens: list[BrightnessScreen] = []
    cur_name: Optional[str] = None
    cur_connected = False
    cur_pos = ""
    cur_bright = 1.0

    def _flush() -> None:
        if cur_name and cur_connected:
            connected.append(cur_name)
            if cur_pos:
                active.append((cur_name, cur_pos))
            label = f"Screen {len(xrandr_screens) + 1}"
            xrandr_screens.append(
                BrightnessScreen(cur_name, label, "xrandr", _clamp(cur_bright, 0.0, 1.0))
            )

    for line in out.splitlines():
        if line and not line[0].isspace():
            _flush()
            parts = line.split()
            cur_name = parts[0] if parts and _SAFE_OUTPUT_RE.fullmatch(parts[0]) else None
            cur_connected = len(parts) >= 2 and parts[1] == "connected"
            cur_pos = ""
            cur_bright = 1.0
            if cur_connected:
                m_geom = re.search(r"\b\d+x\d+\+(\d+\+\d+)\b", line)
                if m_geom:
                    cur_pos = m_geom.group(1)
        elif cur_name and cur_connected:
            m_b = re.match(r"^\s+Brightness:\s*([0-9.]+)", line)
            if m_b:
                try:
                    cur_bright = float(m_b.group(1))
                except ValueError:
                    pass
    _flush()

    mode: Optional[ProjectMode] = None
    if len(connected) >= 2:
        if len(active) == 1:
            mode = ProjectMode.PC_ONLY if active[0][0] == connected[0] else ProjectMode.SECOND_ONLY
        elif len(active) >= 2:
            positions = {pos for _, pos in active}
            mode = ProjectMode.DUPLICATE if len(positions) == 1 else ProjectMode.EXTEND

    return (connected, xrandr_screens, mode)


def _set_brightness(screen: BrightnessScreen, level: float) -> None:
    clamped = _clamp(level, 0.0, 1.0)
    if screen.backend == "backlight":
        if shutil.which("brightnessctl") and _SAFE_DEVICE_RE.fullmatch(screen.id):
            pct = max(1, min(100, round(clamped * 100)))
            _run_cmd(["brightnessctl", "-q", "-d", screen.id, "set", f"{pct}%"])
    elif screen.backend == "xrandr":
        if shutil.which("xrandr") and _SAFE_OUTPUT_RE.fullmatch(screen.id):
            safe_val = max(_X11_BRIGHTNESS_MIN, clamped)
            _run_cmd(["xrandr", "--output", screen.id, "--brightness", f"{safe_val:.2f}"])


def _apply_project_mode(mode: ProjectMode, outputs: list[str]) -> None:
    if not shutil.which("xrandr") or len(outputs) < 2:
        return
    primary, secondary = outputs[0], outputs[1]
    if not (_SAFE_OUTPUT_RE.fullmatch(primary) and _SAFE_OUTPUT_RE.fullmatch(secondary)):
        return
    if mode is ProjectMode.PC_ONLY:
        _run_cmd(["xrandr", "--output", primary, "--auto", "--output", secondary, "--off"])
    elif mode is ProjectMode.SECOND_ONLY:
        _run_cmd(["xrandr", "--output", primary, "--off", "--output", secondary, "--auto"])
    elif mode is ProjectMode.DUPLICATE:
        _run_cmd(["xrandr", "--output", primary, "--auto", "--output", secondary, "--auto", "--same-as", primary])
    elif mode is ProjectMode.EXTEND:
        _run_cmd(["xrandr", "--output", primary, "--auto", "--output", secondary, "--auto", "--right-of", primary])


# --- Wi-Fi & Airplane (nmcli) ---


def _probe_wifi(scan_list: bool, rescan: bool) -> tuple[
    Optional[bool],
    Optional[str],
    Optional[str],
    list[WifiNet],
    bool,
]:
    if not shutil.which("nmcli"):
        return (None, None, None, [], False)

    ok_dev, dev_out, dev_to = _run_cmd_status(
        ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"]
    )
    if not ok_dev:
        return (None, None, None, [], dev_to)

    wifi_iface: Optional[str] = None
    active_conn: Optional[str] = None
    for line in dev_out.splitlines():
        cols = _split_nmcli_terse(line)
        if len(cols) >= 4 and cols[1] == "wifi":
            wifi_iface = cols[0]
            if cols[2] == "connected" and cols[3]:
                active_conn = cols[3]
            break

    if wifi_iface is None:
        return (None, None, None, [], False)

    ok_radio, radio_out = _run_cmd(["nmcli", "radio", "wifi"])
    wifi_on: Optional[bool] = None
    if ok_radio:
        val = radio_out.strip().lower()
        if val == "enabled":
            wifi_on = True
        elif val == "disabled":
            wifi_on = False

    networks: list[WifiNet] = []
    scan_timed_out = False
    if scan_list and wifi_on is True:
        cmd = [
            "nmcli",
            "-t",
            "-f",
            "IN-USE,SSID,SIGNAL,SECURITY",
            "device",
            "wifi",
            "list",
            "--rescan",
            "yes" if rescan else "no",
        ]
        ok_list, list_out, scan_timed_out = _run_cmd_status(cmd, timeout=SCAN_TIMEOUT_S)
        if ok_list:
            best_by_ssid: dict[str, WifiNet] = {}
            for raw in list_out.splitlines():
                cols = _split_nmcli_terse(raw)
                if len(cols) < 4:
                    continue
                connected = cols[0].strip() == "*"
                ssid = cols[1]
                if not ssid:
                    continue
                try:
                    sig = int(cols[2].strip())
                except ValueError:
                    sig = 0
                secure = bool(cols[3].strip() and cols[3].strip() != "--")
                cand = WifiNet(
                    ssid=ssid,
                    bars=_percent_to_bars(sig),
                    secure=secure,
                    connected=connected,
                    iface=wifi_iface,
                )
                prev = best_by_ssid.get(ssid)
                if prev is None or (cand.connected and not prev.connected) or (
                    cand.connected == prev.connected and cand.bars > prev.bars
                ):
                    best_by_ssid[ssid] = cand
            networks = sorted(
                best_by_ssid.values(),
                key=lambda n: (not n.connected, -n.bars, n.ssid.lower()),
            )
            for net in networks:
                if net.connected:
                    active_conn = net.ssid
                    break

    return (wifi_on, active_conn if wifi_on else None, wifi_iface, networks, scan_timed_out)


def _set_wifi(enabled: bool) -> None:
    if shutil.which("nmcli"):
        _run_cmd(["nmcli", "radio", "wifi", "on" if enabled else "off"])


def _set_airplane(enabled: bool) -> None:
    if shutil.which("nmcli"):
        _run_cmd(["nmcli", "radio", "all", "off" if enabled else "on"])
    if shutil.which("rfkill"):
        _run_cmd(["rfkill", "block" if enabled else "unblock", "all"])


def _connect_wifi(ssid: str) -> Optional[str]:
    if not shutil.which("nmcli") or not ssid:
        return "Wi-Fi tool unavailable."
    if "\x00" in ssid or "\n" in ssid or "\r" in ssid or ssid.startswith("-"):
        return "Use More Wi-Fi settings for this network name."
    ok, _ = _run_cmd(["nmcli", "connection", "up", "id", ssid], timeout=SCAN_TIMEOUT_S)
    if ok:
        return None
    ok2, _ = _run_cmd(["nmcli", "device", "wifi", "connect", ssid], timeout=SCAN_TIMEOUT_S)
    if ok2:
        return None
    return "Could not connect. Try More Wi-Fi settings."


def _disconnect_wifi(iface: str) -> None:
    if shutil.which("nmcli") and iface and _SAFE_IFACE_RE.fullmatch(iface):
        _run_cmd(["nmcli", "device", "disconnect", iface])


# --- Bluetooth (bluetoothctl) ---


def _bt_is_audio(info_text: str) -> bool:
    lower = info_text.lower()
    if any(tok in lower for tok in ("icon: audio", "headset", "headphone", "speaker")):
        return True
    return any(uuid in lower for uuid in ("0000110b", "0000111e", "00001108"))


def _parse_bt_device_lines(raw_text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in _strip_ansi(raw_text).splitlines():
        m_dev = re.match(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.*)$", line.strip())
        if not m_dev:
            continue
        addr, fallback_name = m_dev.group(1), m_dev.group(2).strip()
        if _MAC_RE.fullmatch(addr):
            out.append((addr, fallback_name))
    return out


def _probe_bluetooth(
    scan_devices: bool,
) -> tuple[Optional[bool], Optional[tuple[str, Optional[int]]], list[BtDevice], bool]:
    if not shutil.which("bluetoothctl"):
        return (None, None, [], False)

    ok_show, show_raw, show_to = _run_cmd_status(["bluetoothctl", "show"])
    if not ok_show:
        return (None, None, [], show_to)
    show = _strip_ansi(show_raw)
    if "No default controller" in show:
        return (None, None, [], False)

    bt_on: Optional[bool] = None
    m_pow = re.search(r"Powered:\s*(yes|no)", show, re.IGNORECASE)
    if m_pow:
        bt_on = m_pow.group(1).lower() == "yes"

    if bt_on is not True:
        return (bt_on, None, [], False)

    connected_summary: Optional[tuple[str, Optional[int]]] = None
    devices: list[BtDevice] = []
    timed_out = False

    # Fast path when only the tile label is needed: query connected devices directly.
    if not scan_devices:
        ok_conn, conn_raw, conn_to = _run_cmd_status(["bluetoothctl", "devices", "Connected"])
        if ok_conn:
            for addr, fallback_name in _parse_bt_device_lines(conn_raw):
                ok_info, info_raw, info_to = _run_cmd_status(["bluetoothctl", "info", addr])
                timed_out = timed_out or info_to
                info = _strip_ansi(info_raw) if ok_info else ""
                m_name = re.search(r"^\s*Name:\s*(.+)$", info, re.MULTILINE)
                name = m_name.group(1).strip() if m_name else fallback_name
                m_bat = re.search(r"Battery Percentage:.*\((\d+)\)", info)
                bat_pct = max(0, min(100, int(m_bat.group(1)))) if m_bat else None
                connected_summary = (name, bat_pct)
                break
            return (bt_on, connected_summary, [], timed_out)
        if conn_to:
            return (bt_on, None, [], True)

    ok_dev, dev_raw, dev_to = _run_cmd_status(["bluetoothctl", "devices", "Paired"])
    if not ok_dev and not dev_to:
        ok_dev, dev_raw, dev_to = _run_cmd_status(["bluetoothctl", "paired-devices"])
    if not ok_dev:
        return (bt_on, None, [], dev_to)

    for addr, fallback_name in _parse_bt_device_lines(dev_raw):
        if not scan_devices and connected_summary is not None:
            break
        ok_info, info_raw, info_to = _run_cmd_status(["bluetoothctl", "info", addr])
        timed_out = timed_out or info_to
        info = _strip_ansi(info_raw) if ok_info else ""
        m_name = re.search(r"^\s*Name:\s*(.+)$", info, re.MULTILINE)
        name = m_name.group(1).strip() if m_name else fallback_name
        connected = bool(re.search(r"^\s*Connected:\s*yes\b", info, re.MULTILINE))
        m_bat = re.search(r"Battery Percentage:.*\((\d+)\)", info)
        bat_pct = max(0, min(100, int(m_bat.group(1)))) if m_bat else None
        if connected and connected_summary is None:
            connected_summary = (name, bat_pct)
        if scan_devices:
            devices.append(
                BtDevice(
                    address=addr,
                    name=name,
                    connected=connected,
                    audio=_bt_is_audio(info),
                    battery=bat_pct,
                )
            )
    if scan_devices:
        devices.sort(key=lambda d: (not d.connected, not d.audio, d.name.lower()))

    return (bt_on, connected_summary, devices, timed_out)


def _set_bluetooth(enabled: bool) -> None:
    if enabled and shutil.which("rfkill"):
        _run_cmd(["rfkill", "unblock", "bluetooth"])
    if shutil.which("bluetoothctl"):
        _run_cmd(["bluetoothctl", "power", "on" if enabled else "off"])


def _set_bt_connection(address: str, connect: bool) -> Optional[str]:
    if not shutil.which("bluetoothctl") or not _MAC_RE.fullmatch(address):
        return "Bluetooth tool unavailable."
    ok, _ = _run_cmd(
        ["bluetoothctl", "connect" if connect else "disconnect", address],
        timeout=SCAN_TIMEOUT_S,
    )
    if not ok:
        return "Could not update Bluetooth device."
    return None


# --- Energy saver, Night light, Accessibility (powerprofilesctl, gsettings, redshift fallback) ---


def _probe_energy_saver() -> Optional[bool]:
    if not shutil.which("powerprofilesctl"):
        return None
    ok, out = _run_cmd(["powerprofilesctl", "get"])
    if not ok:
        return None
    profile = out.strip().lower()
    if not profile:
        return None
    return profile == "power-saver"


def _set_energy_saver(enabled: bool) -> None:
    if shutil.which("powerprofilesctl"):
        _run_cmd(["powerprofilesctl", "set", "power-saver" if enabled else "balanced"])


def _find_gsettings_key(candidates: tuple[tuple[str, str], ...]) -> Optional[tuple[str, str]]:
    if not shutil.which("gsettings"):
        return None
    with _gsettings_cache_lock:
        if candidates in _gsettings_key_cache:
            return _gsettings_key_cache[candidates]

    found: Optional[tuple[str, str]] = None
    had_timeout = False
    for schema, key in candidates:
        ok, out, timed_out = _run_cmd_status(["gsettings", "list-keys", schema])
        if timed_out:
            had_timeout = True
            continue
        if ok and key in out.splitlines():
            found = (schema, key)
            break

    if found is not None or not had_timeout:
        with _gsettings_cache_lock:
            _gsettings_key_cache[candidates] = found
    return found


def _read_gsettings_bool(candidates: tuple[tuple[str, str], ...]) -> Optional[bool]:
    found = _find_gsettings_key(candidates)
    if found is None:
        return None
    schema, key = found
    ok, out = _run_cmd(["gsettings", "get", schema, key])
    if not ok:
        return None
    val = out.strip().lower()
    if val == "true":
        return True
    if val == "false":
        return False
    return None


def _write_gsettings_bool(candidates: tuple[tuple[str, str], ...], value: bool) -> bool:
    found = _find_gsettings_key(candidates)
    if found is None:
        return False
    schema, key = found
    ok, _ = _run_cmd(["gsettings", "set", schema, key, "true" if value else "false"])
    return ok


def _probe_night_light(redshift_active: bool) -> Optional[bool]:
    builtin = _read_gsettings_bool(_NIGHT_LIGHT_KEYS)
    if builtin is not None:
        return builtin
    if shutil.which("redshift"):
        return redshift_active
    return None


def _set_night_light(enabled: bool) -> Optional[str]:
    if _write_gsettings_bool(_NIGHT_LIGHT_KEYS, enabled):
        return None
    if shutil.which("redshift"):
        if enabled:
            ok, _ = _run_cmd(["redshift", "-P", "-O", str(_DEFAULT_NIGHT_TEMP_K)])
        else:
            ok, _ = _run_cmd(["redshift", "-x"])
        return None if ok else "Couldn't toggle Night light"
    return "Couldn't toggle Night light"


def _probe_access() -> AccessState:
    orca_on: Optional[bool] = None
    if shutil.which("orca"):
        ok, _ = _run_cmd(["pgrep", "-x", "orca"])
        orca_on = ok
    return AccessState(
        magnifier=_read_gsettings_bool(_MAGNIFIER_KEYS),
        screen_reader=orca_on,
        sticky_keys=_read_gsettings_bool(_STICKY_KEYS),
        slow_keys=_read_gsettings_bool(_SLOW_KEYS),
        bounce_keys=_read_gsettings_bool(_BOUNCE_KEYS),
    )


def _set_access_item(item: AccessItem, enabled: bool) -> None:
    if item is AccessItem.MAGNIFIER:
        _write_gsettings_bool(_MAGNIFIER_KEYS, enabled)
    elif item is AccessItem.STICKY_KEYS:
        _write_gsettings_bool(_STICKY_KEYS, enabled)
    elif item is AccessItem.SLOW_KEYS:
        _write_gsettings_bool(_SLOW_KEYS, enabled)
    elif item is AccessItem.BOUNCE_KEYS:
        _write_gsettings_bool(_BOUNCE_KEYS, enabled)
    elif item is AccessItem.SCREEN_READER and shutil.which("orca"):
        if enabled:
            try:
                subprocess.Popen(
                    ["orca"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass
        else:
            _run_cmd(["pkill", "-x", "orca"])


# --- Quick Controls Panel ---


class ControlsPanel(BasePanel):
    """GTK 3 Quick Controls tab; system probing runs only while the tab is open."""

    panel_id = PanelId.CONTROLS

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._state: Optional[ControlsState] = None
        self._lock = threading.Lock()
        self._run_counter = 0
        self._service_run_id: Optional[int] = None
        self._stop_event: Optional[threading.Event] = None
        self._wake_event: Optional[threading.Event] = None
        self._service_thread: Optional[threading.Thread] = None
        self._settle_timer: Optional[int] = None
        self._stopped = False

        self._action_gen = 0
        self._detail: Optional[DetailKind] = None
        self._detail_opened_at: float = 0.0
        self._rescan_requested = False
        self._pending: Optional[str] = None
        self._night_redshift_on = False
        self._screen_index = 0

        self._outputs_open = False
        self._apps_open = False
        self._page = 0
        self._dragging: Optional[tuple[SliderRef, float]] = None
        self._last_send_ms: Optional[int] = None
        self._updating_ui = False

        # Signatures prevent tearing down list rows during pointer clicks or polls
        self._tiles_sig: Optional[tuple[Any, ...]] = None
        self._outputs_sig: Optional[tuple[Any, ...]] = None
        self._apps_sig: Optional[tuple[Any, ...]] = None
        self._detail_sig: Optional[tuple[Any, ...]] = None
        self._app_scales: dict[str, Gtk.Scale] = {}
        self._app_mute_icons: dict[str, Gtk.Image] = {}

        self._css_provider = Gtk.CssProvider()
        self._css_attached = False
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba, bool]] = None

    # --- Theme & CSS ---

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _apply_css(self) -> None:
        theme = self._theme()
        charging = bool(self._state and self._state.battery and self._state.battery[1])
        sig = (theme.tint, theme.text, theme.subtext, theme.accent, charging)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        faint_card = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        faint_btn = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x18)
        faint_chip = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x10)
        faint_tile = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x16)
        faint_missing = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x08)
        faint_row = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x0C)
        faint_row_sel = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1A)
        faint_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x26)
        mute_bg = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x38)
        sel_bg = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x30)
        dim_text = Rgba(theme.subtext.r, theme.subtext.g, theme.subtext.b, 0x90)
        split_line_on = Rgba(ON_ICON.r, ON_ICON.g, ON_ICON.b, 0x40)
        split_line_off = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x30)
        bat_col = battery_colour(charging, theme)

        css = f"""
        .pq-ctl-card {{
            background-color: {faint_card.to_css()};
            border-radius: 14px;
            padding: 8px;
        }}
        .pq-ctl-heading {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 700;
        }}
        .pq-ctl-pct {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-family: monospace;
        }}
        .pq-ctl-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-ctl-error {{
            color: {DANGER.to_css()};
            font-size: 11px;
        }}
        .pq-ctl-round-btn {{
            background-image: none;
            background-color: {faint_btn.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 13px;
            min-width: 26px;
            min-height: 26px;
            padding: 0;
        }}
        .pq-ctl-round-btn:hover {{
            background-color: {faint_hover.to_css()};
        }}
        .pq-ctl-round-muted {{
            background-image: none;
            background-color: {mute_bg.to_css()};
            color: {DANGER.to_css()};
            border: none;
            border-radius: 13px;
            min-width: 26px;
            min-height: 26px;
            padding: 0;
        }}
        .pq-ctl-chip {{
            background-image: none;
            background-color: {faint_chip.to_css()};
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 12px;
            padding: 3px 8px;
            font-size: 11px;
            min-height: 22px;
        }}
        .pq-ctl-chip:hover {{
            background-color: {faint_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-ctl-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            padding: 2px;
            min-width: 24px;
            min-height: 24px;
        }}
        .pq-ctl-icon-btn:hover {{
            background-color: {faint_btn.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-ctl-back {{
            background-image: none;
            background-color: {faint_chip.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 10px;
            min-width: 28px;
            min-height: 26px;
            padding: 0;
        }}
        .pq-ctl-back:hover {{
            background-color: {faint_hover.to_css()};
        }}
        .pq-ctl-scale trough {{
            background-color: {faint_hover.to_css()};
            border-radius: 4px;
            min-height: 6px;
        }}
        .pq-ctl-scale highlight {{
            background-color: {theme.accent.to_css()};
            border-radius: 4px;
            min-height: 6px;
        }}
        .pq-ctl-scale.pq-ctl-muted highlight {{
            background-color: {theme.subtext.to_css()};
        }}
        .pq-ctl-scale slider {{
            background-color: {theme.text.to_css()};
            border: none;
            border-radius: 7px;
            min-width: 14px;
            min-height: 14px;
            margin: -4px 0;
            box-shadow: none;
        }}
        .pq-ctl-tile {{
            background-color: {faint_tile.to_css()};
            border-radius: 10px;
        }}
        .pq-ctl-tile-on {{
            background-color: {theme.accent.to_css()};
            border-radius: 10px;
        }}
        .pq-ctl-tile-missing {{
            background-color: {faint_missing.to_css()};
            border-radius: 10px;
        }}
        .pq-ctl-tile button {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 10px;
            padding: 4px;
            min-height: 36px;
        }}
        .pq-ctl-tile-on button {{
            color: {ON_ICON.to_css()};
        }}
        .pq-ctl-tile-missing button {{
            color: {dim_text.to_css()};
        }}
        .pq-ctl-tile button:hover {{
            background-color: rgba(255, 255, 255, 0.08);
        }}
        .pq-ctl-tile-on button:hover {{
            background-color: rgba(0, 0, 0, 0.08);
        }}
        .pq-ctl-split-sep {{
            background-color: {split_line_off.to_css()};
            min-width: 1px;
            margin: 8px 0;
        }}
        .pq-ctl-tile-on .pq-ctl-split-sep {{
            background-color: {split_line_on.to_css()};
        }}
        .pq-ctl-tile-lbl {{
            color: {theme.text.to_css()};
            font-size: 11px;
        }}
        .pq-ctl-tile-lbl-dim {{
            color: {dim_text.to_css()};
            font-size: 11px;
        }}
        .pq-ctl-row {{
            background-color: {faint_row.to_css()};
            border-radius: 10px;
            padding: 6px 10px;
        }}
        .pq-ctl-row-sel {{
            background-color: {faint_row_sel.to_css()};
            border-left: 3px solid {theme.accent.to_css()};
            border-radius: 10px;
            padding: 6px 10px;
        }}
        .pq-ctl-pick-btn {{
            background-image: none;
            background-color: transparent;
            border: none;
            border-radius: 10px;
            padding: 0;
            box-shadow: none;
        }}
        .pq-ctl-pick-btn:hover .pq-ctl-row {{
            background-color: {faint_row_sel.to_css()};
        }}
        .pq-ctl-row-btn {{
            background-image: none;
            background-color: {faint_btn.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 8px;
            padding: 3px 10px;
            font-size: 11px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-ctl-row-btn:hover {{
            background-color: {faint_hover.to_css()};
        }}
        .pq-ctl-out-btn {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            border-radius: 9px;
            padding: 4px 8px;
            font-size: 11.5px;
        }}
        .pq-ctl-out-btn:hover {{
            background-color: {faint_btn.to_css()};
        }}
        .pq-ctl-out-sel {{
            background-color: {sel_bg.to_css()};
            font-weight: 600;
        }}
        .pq-ctl-dot {{
            background-image: none;
            background-color: {faint_hover.to_css()};
            border: none;
            border-radius: 4px;
            min-width: 7px;
            min-height: 7px;
            padding: 0;
        }}
        .pq-ctl-dot-on {{
            background-color: {theme.text.to_css()};
            min-width: 8px;
            min-height: 8px;
        }}
        .pq-ctl-link {{
            background-image: none;
            background-color: transparent;
            color: {theme.text.to_css()};
            border: none;
            padding: 2px 4px;
            font-size: 11.5px;
        }}
        .pq-ctl-link:hover {{
            text-decoration: underline;
        }}
        .pq-ctl-bat-icon {{
            color: {bat_col.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("controls CSS update failed: %s", exc)

    # --- UI construction ---

    def _make_slider(self, ref: SliderRef) -> Gtk.Scale:
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.01)
        scale.set_draw_value(False)
        scale.set_hexpand(True)
        scale.set_can_focus(False)
        scale.get_style_context().add_class("pq-ctl-scale")
        scale.connect("button-press-event", self._on_slider_press, ref)
        scale.connect("button-release-event", self._on_slider_release, ref)
        scale.connect("grab-broken-event", self._on_slider_grab_broken, ref)
        scale.connect("value-changed", self._on_slider_changed, ref)
        return scale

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
        self._root_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._root_stack.set_transition_duration(100)

        # 1. Loading view
        loading_lbl = Gtk.Label(label="Loading controls…")
        loading_lbl.get_style_context().add_class("pq-ctl-sub")
        loading_lbl.set_halign(Gtk.Align.CENTER)
        loading_lbl.set_valign(Gtk.Align.CENTER)
        self._root_stack.add_named(loading_lbl, "loading")

        # 2. Main controls view (left cards + footer | right tile pages)
        main_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        # Left column stack: cards / outputs / apps
        self._left_stack = Gtk.Stack()
        self._left_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._left_stack.set_size_request(210, -1)
        self._left_stack.set_hexpand(False)

        # 2a. Volume + Brightness cards
        cards_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        vol_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        vol_card.get_style_context().add_class("pq-ctl-card")
        vol_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._vol_mute_btn = Gtk.Button()
        self._vol_mute_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._vol_mute_btn.set_focus_on_click(False)
        self._vol_mute_btn.get_style_context().add_class("pq-ctl-round-btn")
        self._vol_mute_icon = Gtk.Image.new_from_icon_name(
            "audio-volume-high-symbolic", Gtk.IconSize.MENU
        )
        self._vol_mute_btn.set_image(self._vol_mute_icon)
        self._vol_mute_btn.connect("clicked", self._on_speaker_mute)
        vol_lbl = Gtk.Label(label="Volume")
        vol_lbl.get_style_context().add_class("pq-ctl-heading")
        vol_lbl.set_xalign(0.0)
        vol_lbl.set_hexpand(True)
        self._vol_pct = Gtk.Label(label="")
        self._vol_pct.get_style_context().add_class("pq-ctl-pct")
        self._vol_pct.set_no_show_all(True)
        vol_head.pack_start(self._vol_mute_btn, False, False, 0)
        vol_head.pack_start(vol_lbl, True, True, 0)
        vol_head.pack_start(self._vol_pct, False, False, 0)

        self._vol_scale = self._make_slider(SliderRef(SliderKind.VOLUME))

        vol_out_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._output_chip_btn = Gtk.Button()
        self._output_chip_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._output_chip_btn.set_focus_on_click(False)
        self._output_chip_btn.get_style_context().add_class("pq-ctl-chip")
        out_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        out_inner.pack_start(
            Gtk.Image.new_from_icon_name("audio-speakers-symbolic", Gtk.IconSize.MENU),
            False,
            False,
            0,
        )
        self._output_chip_lbl = Gtk.Label(label="No output device")
        self._output_chip_lbl.set_xalign(0.0)
        self._output_chip_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._output_chip_lbl.set_max_width_chars(18)
        self._output_chip_lbl.set_hexpand(True)
        self._output_chevron = Gtk.Image.new_from_icon_name(
            "pan-end-symbolic", Gtk.IconSize.MENU
        )
        self._output_chevron.set_no_show_all(True)
        out_inner.pack_start(self._output_chip_lbl, True, True, 0)
        out_inner.pack_start(self._output_chevron, False, False, 0)
        self._output_chip_btn.add(out_inner)
        self._output_chip_btn.connect("clicked", self._on_toggle_outputs)

        self._apps_btn = Gtk.Button()
        self._apps_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._apps_btn.set_focus_on_click(False)
        self._apps_btn.get_style_context().add_class("pq-ctl-chip")
        self._apps_btn.set_tooltip_text("Volume per app")
        self._apps_btn.set_image(
            Gtk.Image.new_from_icon_name("multimedia-volume-control-symbolic", Gtk.IconSize.MENU)
        )
        self._apps_btn.connect("clicked", self._on_toggle_apps)

        vol_out_row.pack_start(self._output_chip_btn, True, True, 0)
        vol_out_row.pack_start(self._apps_btn, False, False, 0)

        vol_card.pack_start(vol_head, False, False, 0)
        vol_card.pack_start(self._vol_scale, False, False, 0)
        vol_card.pack_start(vol_out_row, False, False, 0)

        # Brightness card
        br_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        br_card.get_style_context().add_class("pq-ctl-card")
        br_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        br_icon_box = Gtk.Box()
        br_icon_box.get_style_context().add_class("pq-ctl-round-btn")
        br_icon_box.set_size_request(26, 26)
        br_icon_box.set_valign(Gtk.Align.CENTER)
        br_img = Gtk.Image.new_from_icon_name("display-brightness-symbolic", Gtk.IconSize.MENU)
        br_img.set_halign(Gtk.Align.CENTER)
        br_img.set_valign(Gtk.Align.CENTER)
        br_icon_box.pack_start(br_img, True, True, 0)
        br_lbl = Gtk.Label(label="Brightness")
        br_lbl.get_style_context().add_class("pq-ctl-heading")
        br_lbl.set_xalign(0.0)
        br_lbl.set_hexpand(True)
        self._br_pct_top = Gtk.Label()
        self._br_pct_top.get_style_context().add_class("pq-ctl-pct")
        self._br_pct_top.set_no_show_all(True)
        self._screen_chip_btn = Gtk.Button()
        self._screen_chip_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._screen_chip_btn.set_focus_on_click(False)
        self._screen_chip_btn.get_style_context().add_class("pq-ctl-chip")
        self._screen_chip_btn.set_no_show_all(True)
        self._screen_chip_btn.connect("clicked", self._on_switch_screen)
        br_head.pack_start(br_icon_box, False, False, 0)
        br_head.pack_start(br_lbl, True, True, 0)
        br_head.pack_start(self._br_pct_top, False, False, 0)
        br_head.pack_start(self._screen_chip_btn, False, False, 0)

        self._br_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._br_scale = self._make_slider(SliderRef(SliderKind.BRIGHTNESS))
        self._br_pct_row = Gtk.Label()
        self._br_pct_row.get_style_context().add_class("pq-ctl-pct")
        self._br_pct_row.set_no_show_all(True)
        self._br_row.pack_start(self._br_scale, True, True, 0)
        self._br_row.pack_start(self._br_pct_row, False, False, 0)
        self._br_row.set_no_show_all(True)

        self._br_na_lbl = Gtk.Label(label="Not adjustable on this screen")
        self._br_na_lbl.get_style_context().add_class("pq-ctl-sub")
        self._br_na_lbl.set_xalign(0.0)
        self._br_na_lbl.set_no_show_all(True)

        br_card.pack_start(br_head, False, False, 0)
        br_card.pack_start(self._br_row, False, False, 0)
        br_card.pack_start(self._br_na_lbl, False, False, 0)

        cards_col.pack_start(vol_card, False, False, 0)
        cards_col.pack_start(br_card, False, False, 0)
        self._left_stack.add_named(cards_col, "cards")

        # 2b. Sound outputs list
        out_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        out_card.get_style_context().add_class("pq-ctl-card")
        out_head = self._build_subcard_header("Sound output", self._on_toggle_outputs)
        self._outputs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        out_scroll = Gtk.ScrolledWindow()
        out_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        out_scroll.set_overlay_scrolling(True)
        out_scroll.add(self._outputs_box)
        out_card.pack_start(out_head, False, False, 0)
        out_card.pack_start(out_scroll, True, True, 0)
        self._left_stack.add_named(out_card, "outputs")

        # 2c. Per-app volume mixer
        apps_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        apps_card.get_style_context().add_class("pq-ctl-card")
        apps_head = self._build_subcard_header("Volume per app", self._on_toggle_apps)
        self._apps_empty_lbl = Gtk.Label(label="No app is playing sound")
        self._apps_empty_lbl.get_style_context().add_class("pq-ctl-sub")
        self._apps_empty_lbl.set_xalign(0.0)
        self._apps_empty_lbl.set_no_show_all(True)
        self._apps_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        apps_scroll = Gtk.ScrolledWindow()
        apps_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        apps_scroll.set_overlay_scrolling(True)
        apps_scroll.add(self._apps_list_box)
        apps_card.pack_start(apps_head, False, False, 0)
        apps_card.pack_start(self._apps_empty_lbl, False, False, 0)
        apps_card.pack_start(apps_scroll, True, True, 0)
        self._left_stack.add_named(apps_card, "apps")

        # Right side: paged tiles + page dots
        right_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        right_row.set_hexpand(True)
        self._tile_stack = Gtk.Stack()
        self._tile_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_UP_DOWN)
        self._tile_stack.set_transition_duration(140)
        self._tile_stack.add_events(Gdk.EventMask.SCROLL_MASK)
        self._tile_stack.connect("scroll-event", self._on_tiles_scroll)

        self._dots_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._dots_box.set_valign(Gtk.Align.CENTER)

        right_row.pack_start(self._tile_stack, True, True, 0)
        right_row.pack_start(self._dots_box, False, False, 0)

        columns.pack_start(self._left_stack, False, False, 0)
        columns.pack_start(right_row, True, True, 0)

        # Footer (battery, error, settings button)
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._bat_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self._bat_box.set_no_show_all(True)
        self._bat_icon = Gtk.Image()
        self._bat_icon.get_style_context().add_class("pq-ctl-bat-icon")
        self._bat_lbl = Gtk.Label()
        self._bat_lbl.get_style_context().add_class("pq-ctl-pct")
        self._bat_box.pack_start(self._bat_icon, False, False, 0)
        self._bat_box.pack_start(self._bat_lbl, False, False, 0)

        self._footer_err = Gtk.Label()
        self._footer_err.get_style_context().add_class("pq-ctl-error")
        self._footer_err.set_xalign(0.0)
        self._footer_err.set_ellipsize(Pango.EllipsizeMode.END)
        self._footer_err.set_no_show_all(True)

        self._settings_btn = Gtk.Button()
        self._settings_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._settings_btn.set_focus_on_click(False)
        self._settings_btn.get_style_context().add_class("pq-ctl-icon-btn")
        self._settings_btn.set_tooltip_text("System settings")
        self._settings_btn.set_image(
            Gtk.Image.new_from_icon_name("emblem-system-symbolic", Gtk.IconSize.MENU)
        )
        self._settings_btn.connect("clicked", self._on_open_settings)

        footer.pack_start(self._bat_box, False, False, 0)
        footer.pack_start(self._footer_err, True, True, 0)
        footer.pack_end(self._settings_btn, False, False, 0)

        main_vbox.pack_start(columns, True, True, 0)
        main_vbox.pack_start(footer, False, False, 0)
        self._root_stack.add_named(main_vbox, "main")

        # 3. Detail page (Wi-Fi / Bluetooth / Accessibility / Project / Cast)
        detail_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        detail_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        back_btn = Gtk.Button()
        back_btn.set_relief(Gtk.ReliefStyle.NONE)
        back_btn.set_focus_on_click(False)
        back_btn.get_style_context().add_class("pq-ctl-back")
        back_btn.set_image(Gtk.Image.new_from_icon_name("go-previous-symbolic", Gtk.IconSize.MENU))
        back_btn.connect("clicked", self._on_detail_back)
        self._detail_title = Gtk.Label()
        self._detail_title.get_style_context().add_class("pq-ctl-heading")
        self._detail_title.set_xalign(0.0)
        self._detail_radio_sw = Gtk.Switch()
        self._detail_radio_sw.set_valign(Gtk.Align.CENTER)
        self._detail_radio_sw.set_can_focus(False)
        self._detail_radio_sw.set_no_show_all(True)
        self._detail_radio_sw.connect("state-set", self._on_detail_radio_switch)
        detail_head.pack_start(back_btn, False, False, 0)
        detail_head.pack_start(self._detail_title, True, True, 0)
        detail_head.pack_end(self._detail_radio_sw, False, False, 0)

        self._detail_rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._detail_scroll = Gtk.ScrolledWindow()
        self._detail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._detail_scroll.set_overlay_scrolling(True)
        self._detail_scroll.add(self._detail_rows_box)
        self._detail_empty_lbl = Gtk.Label()
        self._detail_empty_lbl.get_style_context().add_class("pq-ctl-sub")
        self._detail_empty_lbl.set_line_wrap(True)
        self._detail_empty_lbl.set_justify(Gtk.Justification.CENTER)
        self._detail_empty_lbl.set_valign(Gtk.Align.CENTER)
        self._detail_empty_lbl.set_no_show_all(True)

        detail_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        detail_body.pack_start(self._detail_empty_lbl, True, True, 0)
        detail_body.pack_start(self._detail_scroll, True, True, 0)

        detail_foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._detail_link_btn = Gtk.Button()
        self._detail_link_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._detail_link_btn.set_focus_on_click(False)
        self._detail_link_btn.get_style_context().add_class("pq-ctl-link")
        self._detail_link_btn.connect("clicked", self._on_detail_more_settings)
        self._detail_err_lbl = Gtk.Label()
        self._detail_err_lbl.get_style_context().add_class("pq-ctl-error")
        self._detail_err_lbl.set_xalign(1.0)
        self._detail_err_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._detail_err_lbl.set_no_show_all(True)
        self._detail_rescan_btn = Gtk.Button()
        self._detail_rescan_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._detail_rescan_btn.set_focus_on_click(False)
        self._detail_rescan_btn.get_style_context().add_class("pq-ctl-icon-btn")
        self._detail_rescan_btn.set_tooltip_text("Refresh")
        self._detail_rescan_btn.set_no_show_all(True)
        self._detail_rescan_btn.set_image(
            Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU)
        )
        self._detail_rescan_btn.connect("clicked", self._on_detail_rescan)
        detail_foot.pack_start(self._detail_link_btn, False, False, 0)
        detail_foot.pack_start(self._detail_err_lbl, True, True, 0)
        detail_foot.pack_end(self._detail_rescan_btn, False, False, 0)

        detail_vbox.pack_start(detail_head, False, False, 0)
        detail_vbox.pack_start(detail_body, True, True, 0)
        detail_vbox.pack_start(detail_foot, False, False, 0)
        self._root_stack.add_named(detail_vbox, "detail")

        self._root_stack.show_all()
        self._root_stack.set_visible_child_name("loading")
        self._apply_css()
        return self._root_stack

    def _build_subcard_header(
        self,
        title: str,
        on_back: Callable[[Gtk.Button], None],
    ) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_focus_on_click(False)
        btn.get_style_context().add_class("pq-ctl-back")
        btn.set_image(Gtk.Image.new_from_icon_name("go-previous-symbolic", Gtk.IconSize.MENU))
        btn.connect("clicked", on_back)
        lbl = Gtk.Label(label=title)
        lbl.get_style_context().add_class("pq-ctl-heading")
        lbl.set_xalign(0.0)
        row.pack_start(btn, False, False, 0)
        row.pack_start(lbl, True, True, 0)
        return row

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._apply_css()
        self._refresh_ui()
        self._start_service()

    def on_close(self) -> None:
        super().on_close()
        self._cancel_settle_timer()
        self._stop_service()
        self._dragging = None
        self._last_send_ms = None
        self._outputs_open = False
        self._apps_open = False
        with self._lock:
            self._detail = None
            self._rescan_requested = False
        self._detail_sig = None
        self._pending = None
        if self._widget is not None:
            self._left_stack.set_visible_child_name("cards")
            self._root_stack.set_visible_child_name(
                "main" if self._state is not None else "loading"
            )

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._apply_css()

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_settle_timer()
        self._stop_service()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Background service thread (active only while tab is open, non-blocking stop) ---

    def _start_service(self) -> None:
        if (
            self._service_run_id is not None
            and self._service_thread is not None
            and self._service_thread.is_alive()
        ):
            if self._wake_event is not None:
                self._wake_event.set()
            return
        self._run_counter += 1
        run_id = self._run_counter
        stop_ev = threading.Event()
        wake_ev = threading.Event()
        self._service_run_id = run_id
        self._stop_event = stop_ev
        self._wake_event = wake_ev
        thread = threading.Thread(
            target=self._service_loop,
            args=(run_id, stop_ev, wake_ev),
            name="pillqube-controls",
            daemon=True,
        )
        self._service_thread = thread
        thread.start()

    def _stop_service(self) -> None:
        # Signal exit immediately without blocking the GTK main thread.
        self._service_run_id = None
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        self._stop_event = None
        self._wake_event = None
        self._service_thread = None

    def _wake_service(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def _cancel_settle_timer(self) -> None:
        if self._settle_timer is not None:
            GLib.source_remove(self._settle_timer)
            self._settle_timer = None

    def _next_gen(self) -> int:
        with self._lock:
            self._action_gen += 1
            return self._action_gen

    def _get_gen(self) -> int:
        with self._lock:
            return self._action_gen

    def _dispatch_action(
        self,
        work: Callable[[], Optional[str]],
    ) -> None:
        gen = self._next_gen()

        def _runner() -> Optional[str]:
            try:
                return work()
            except Exception as exc:  # noqa: BLE001
                logger.debug("controls action failed: %s", exc)
                return None

        def _done(err_msg: Optional[str], _exc: Optional[Exception]) -> None:
            if self._stopped or not self._is_open:
                return
            if err_msg and self._state is not None and gen == self._get_gen():
                self._state.error = err_msg
                self._pending = None
                self._refresh_ui()
            if gen == self._get_gen():
                self._cancel_settle_timer()
                self._settle_timer = GLib.timeout_add(
                    int(SETTLE_DELAY_S * 1000), self._wake_after_action
                )

        run_background(_runner, _done)

    def _wake_after_action(self) -> bool:
        self._settle_timer = None
        if not self._stopped and self._is_open:
            self._wake_service()
        return False

    def _service_loop(
        self,
        run_id: int,
        stop_ev: threading.Event,
        wake_ev: threading.Event,
    ) -> None:
        last_full: Optional[ControlsState] = None
        while not stop_ev.is_set():
            with self._lock:
                gen = self._action_gen
                detail = self._detail
                detail_opened = self._detail_opened_at
                do_rescan = self._rescan_requested
                self._rescan_requested = False
                redshift_on = self._night_redshift_on
                screen_idx = self._screen_index

            # On radio detail pages, skip unrelated probes so scans stay snappy.
            if detail is DetailKind.WIFI and last_full is not None:
                wifi_on, wifi_name, wifi_iface, networks, wifi_to = _probe_wifi(
                    scan_list=True,
                    rescan=do_rescan,
                )
                list_ready = (wifi_on is not True) or bool(networks) or (not wifi_to and not do_rescan)
                fresh = replace(
                    last_full,
                    gen=gen,
                    wifi=wifi_on,
                    wifi_name=wifi_name,
                    wifi_iface=wifi_iface,
                    networks=networks,
                    list_ready=list_ready,
                    list_slow=False,
                    error="Wi-Fi scan timed out" if wifi_to else None,
                )
            elif detail is DetailKind.BLUETOOTH and last_full is not None:
                bt_on, bt_connected, bt_devices, bt_to = _probe_bluetooth(scan_devices=True)
                elapsed = time.monotonic() - detail_opened
                list_ready = (bt_on is not True) or bool(bt_devices) or not bt_to
                list_slow = bt_on is True and not bt_devices and bt_to and elapsed >= BT_SLOW_SECONDS
                fresh = replace(
                    last_full,
                    gen=gen,
                    bluetooth=bt_on,
                    bt_connected=bt_connected,
                    bt_devices=bt_devices,
                    list_ready=list_ready,
                    list_slow=list_slow,
                    error=None,
                )
            else:
                volume, mic_muted, outputs, apps = _probe_audio()
                battery = _probe_battery()
                backlights = _probe_backlight_screens()
                display_outputs, xrandr_screens, project_mode = _probe_xrandr_displays()
                screens = backlights if backlights else xrandr_screens
                if screens:
                    idx = screen_idx % len(screens)
                    cur_screen = screens[idx]
                    brightness: Optional[float] = cur_screen.level
                    screen_label: Optional[str] = cur_screen.label
                else:
                    idx = 0
                    brightness = None
                    screen_label = None

                wifi_on, wifi_name, wifi_iface, networks, wifi_to = _probe_wifi(
                    scan_list=(detail is DetailKind.WIFI),
                    rescan=do_rescan,
                )
                bt_on, bt_connected, bt_devices, bt_to = _probe_bluetooth(
                    scan_devices=(detail is DetailKind.BLUETOOTH),
                )
                if wifi_on is None and bt_on is None:
                    airplane: Optional[bool] = None
                else:
                    airplane = all(
                        state is False for state in (wifi_on, bt_on) if state is not None
                    )
                energy_saver = _probe_energy_saver()
                night_light = _probe_night_light(redshift_on)
                access = _probe_access()

                elapsed = time.monotonic() - detail_opened
                if detail is DetailKind.WIFI:
                    list_ready = (wifi_on is not True) or bool(networks) or (not wifi_to and not do_rescan)
                    list_slow = False
                elif detail is DetailKind.BLUETOOTH:
                    list_ready = (bt_on is not True) or bool(bt_devices) or not bt_to
                    list_slow = bt_on is True and not bt_devices and bt_to and elapsed >= BT_SLOW_SECONDS
                else:
                    list_ready = True
                    list_slow = False

                fresh = ControlsState(
                    gen=gen,
                    volume=volume,
                    mic_muted=mic_muted,
                    outputs=outputs,
                    apps=apps,
                    brightness=brightness,
                    screen_label=screen_label,
                    screen_index=idx,
                    screens=screens,
                    battery=battery,
                    wifi=wifi_on,
                    wifi_name=wifi_name,
                    wifi_iface=wifi_iface,
                    networks=networks,
                    bluetooth=bt_on,
                    bt_connected=bt_connected,
                    bt_devices=bt_devices,
                    airplane=airplane,
                    energy_saver=energy_saver,
                    night_light=night_light,
                    hotspot=None,
                    nearby=None,
                    live_captions=None,
                    access=access,
                    project=project_mode,
                    display_outputs=display_outputs,
                    list_ready=list_ready,
                    list_slow=list_slow,
                    error=None,
                )
                last_full = fresh

            if stop_ev.is_set():
                return
            GLib.idle_add(self._deliver_state, run_id, fresh)
            wake_ev.wait(timeout=POLL_INTERVAL_S)
            wake_ev.clear()

    def _deliver_state(self, run_id: int, incoming: ControlsState) -> bool:
        if self._stopped or not self._is_open or run_id != self._service_run_id:
            return False
        if incoming.gen < self._get_gen():
            return False
        self._pending = None
        self._state = merged(incoming, self._dragging)
        with self._lock:
            self._screen_index = self._state.screen_index
        self._refresh_ui()
        return False

    # --- UI updates ---

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return
        self._apply_css()
        st = self._state
        if st is None:
            self._root_stack.set_visible_child_name("loading")
            return

        if self._detail is not None:
            self._root_stack.set_visible_child_name("detail")
            self._update_detail(st, self._detail)
            return

        self._root_stack.set_visible_child_name("main")
        self._update_volume_card(st)
        self._update_brightness_card(st)
        self._update_footer(st)

        if self._apps_open:
            self._left_stack.set_visible_child_name("apps")
            self._update_apps_list(st)
        elif self._outputs_open:
            self._left_stack.set_visible_child_name("outputs")
            self._update_outputs_list(st)
        else:
            self._left_stack.set_visible_child_name("cards")

        self._update_tiles(st)

    def _update_volume_card(self, st: ControlsState) -> None:
        self._updating_ui = True
        try:
            has = st.volume is not None
            level, muted = st.volume if st.volume is not None else (0.0, False)
            self._vol_mute_btn.set_sensitive(has)
            self._vol_scale.set_sensitive(has)
            self._vol_mute_icon.set_from_icon_name(
                volume_icon_name(level, muted), Gtk.IconSize.MENU
            )
            mute_ctx = self._vol_mute_btn.get_style_context()
            if muted:
                mute_ctx.remove_class("pq-ctl-round-btn")
                mute_ctx.add_class("pq-ctl-round-muted")
            else:
                mute_ctx.remove_class("pq-ctl-round-muted")
                mute_ctx.add_class("pq-ctl-round-btn")

            scale_ctx = self._vol_scale.get_style_context()
            if muted or not has:
                scale_ctx.add_class("pq-ctl-muted")
            else:
                scale_ctx.remove_class("pq-ctl-muted")

            if has:
                self._vol_pct.set_text(_format_percent(level))
                self._vol_pct.show()
                if self._dragging is None or self._dragging[0].kind is not SliderKind.VOLUME:
                    self._vol_scale.set_value(level)
            else:
                self._vol_pct.hide()
                self._vol_scale.set_value(0.0)

            active_out = next((o.name for o in st.outputs if o.default), "No output device")
            self._output_chip_lbl.set_text(active_out)
            multi = len(st.outputs) > 1
            self._output_chip_btn.set_sensitive(multi)
            self._output_chevron.set_visible(multi)
        finally:
            self._updating_ui = False

    def _update_brightness_card(self, st: ControlsState) -> None:
        self._updating_ui = True
        try:
            has = st.brightness is not None
            multi_screens = len(st.screens) > 1 and st.screen_label is not None
            if multi_screens:
                self._br_pct_top.hide()
                self._screen_chip_btn.set_label(st.screen_label or "Screen")
                self._screen_chip_btn.show()
            else:
                self._screen_chip_btn.hide()
                if has and st.brightness is not None:
                    self._br_pct_top.set_text(_format_percent(st.brightness))
                    self._br_pct_top.show()
                else:
                    self._br_pct_top.hide()

            if has and st.brightness is not None:
                self._br_na_lbl.hide()
                self._br_row.show()
                if multi_screens:
                    self._br_pct_row.set_text(_format_percent(st.brightness))
                    self._br_pct_row.show()
                else:
                    self._br_pct_row.hide()
                if self._dragging is None or self._dragging[0].kind is not SliderKind.BRIGHTNESS:
                    self._br_scale.set_value(st.brightness)
            else:
                self._br_row.hide()
                self._br_na_lbl.show()
        finally:
            self._updating_ui = False

    def _update_footer(self, st: ControlsState) -> None:
        if st.battery is not None:
            pct, charging = st.battery
            self._bat_icon.set_from_icon_name(
                battery_icon_name(pct, charging), Gtk.IconSize.MENU
            )
            self._bat_lbl.set_text(f"{pct}%")
            self._bat_box.show()
        else:
            self._bat_box.hide()

        if st.error:
            self._footer_err.set_text(st.error)
            self._footer_err.show()
        else:
            self._footer_err.hide()

    def _update_outputs_list(self, st: ControlsState) -> None:
        sig = tuple((o.id, o.name, o.default) for o in st.outputs)
        if sig == self._outputs_sig:
            return
        self._outputs_sig = sig
        _clear_children(self._outputs_box)
        for out in st.outputs:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            ctx = btn.get_style_context()
            ctx.add_class("pq-ctl-out-btn")
            if out.default:
                ctx.add_class("pq-ctl-out-sel")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label=out.name)
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_hexpand(True)
            row.pack_start(lbl, True, True, 0)
            if out.default:
                row.pack_end(
                    Gtk.Image.new_from_icon_name("object-select-symbolic", Gtk.IconSize.MENU),
                    False,
                    False,
                    0,
                )
            btn.add(row)
            btn.connect("clicked", self._on_pick_output, out.id)
            self._outputs_box.pack_start(btn, False, False, 0)
        self._outputs_box.show_all()

    def _update_apps_list(self, st: ControlsState) -> None:
        dragging_app = (
            self._dragging[0].app_key
            if (self._dragging is not None and self._dragging[0].kind is SliderKind.APP)
            else None
        )
        if not st.apps:
            if dragging_app is not None:
                return
            self._apps_sig = ()
            _clear_children(self._apps_list_box)
            self._app_scales.clear()
            self._app_mute_icons.clear()
            self._apps_empty_lbl.show()
            return

        self._apps_empty_lbl.hide()
        struct_sig = tuple((a.key, a.name, a.muted) for a in st.apps)
        if struct_sig != self._apps_sig and dragging_app is None:
            self._apps_sig = struct_sig
            _clear_children(self._apps_list_box)
            self._app_scales.clear()
            self._app_mute_icons.clear()
            for app in st.apps:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                lbl = Gtk.Label(label=app.name)
                lbl.get_style_context().add_class("pq-ctl-sub")
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                mute_btn = Gtk.Button()
                mute_btn.set_relief(Gtk.ReliefStyle.NONE)
                mute_btn.set_focus_on_click(False)
                mute_btn.get_style_context().add_class("pq-ctl-icon-btn")
                mute_img = Gtk.Image.new_from_icon_name(
                    volume_icon_name(app.level, app.muted), Gtk.IconSize.MENU
                )
                mute_btn.set_image(mute_img)
                mute_btn.connect("clicked", self._on_app_mute, app.key)
                scale = self._make_slider(SliderRef(SliderKind.APP, app.key))
                if app.muted:
                    scale.get_style_context().add_class("pq-ctl-muted")
                self._app_scales[app.key] = scale
                self._app_mute_icons[app.key] = mute_img
                row.pack_start(mute_btn, False, False, 0)
                row.pack_start(scale, True, True, 0)
                box.pack_start(lbl, False, False, 0)
                box.pack_start(row, False, False, 0)
                self._apps_list_box.pack_start(box, False, False, 0)
            self._apps_list_box.show_all()

        self._updating_ui = True
        try:
            for app in st.apps:
                scale = self._app_scales.get(app.key)
                if scale is None or app.key == dragging_app:
                    continue
                scale.set_value(app.level)
        finally:
            self._updating_ui = False

    def _update_tiles(self, st: ControlsState) -> None:
        tiles = build_tiles(st)
        sig = tuple((t.id, t.icon_name, t.label, t.suffix, t.state, t.kind) for t in tiles)
        if sig == self._tiles_sig:
            return
        self._tiles_sig = sig

        _clear_children(self._tile_stack)
        _clear_children(self._dots_box)

        n_pages = max(1, (len(tiles) + TILES_PER_PAGE - 1) // TILES_PER_PAGE)
        self._page = max(0, min(self._page, n_pages - 1))

        for p_idx in range(n_pages):
            grid = Gtk.Grid()
            grid.set_column_spacing(8)
            grid.set_row_spacing(8)
            grid.set_column_homogeneous(True)
            grid.set_valign(Gtk.Align.CENTER)
            chunk = tiles[p_idx * TILES_PER_PAGE : (p_idx + 1) * TILES_PER_PAGE]
            for pos, spec in enumerate(chunk):
                cell = self._build_tile_widget(spec)
                grid.attach(cell, pos % 3, pos // 3, 1, 1)
            self._tile_stack.add_named(grid, f"page-{p_idx}")

        if n_pages > 1:
            for p_idx in range(n_pages):
                dot = Gtk.Button()
                dot.set_relief(Gtk.ReliefStyle.NONE)
                dot.set_focus_on_click(False)
                dot.get_style_context().add_class("pq-ctl-dot")
                if p_idx == self._page:
                    dot.get_style_context().add_class("pq-ctl-dot-on")
                dot.connect("clicked", self._on_pick_page, p_idx)
                self._dots_box.pack_start(dot, False, False, 0)

        self._tile_stack.show_all()
        self._dots_box.show_all()
        self._tile_stack.set_visible_child_name(f"page-{self._page}")

    def _build_tile_widget(self, spec: TileSpec) -> Gtk.Widget:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        btn_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        wrap_ctx = btn_wrap.get_style_context()
        if spec.state is TileState.ON:
            wrap_ctx.add_class("pq-ctl-tile-on")
        elif spec.state is TileState.MISSING:
            wrap_ctx.add_class("pq-ctl-tile-missing")
        else:
            wrap_ctx.add_class("pq-ctl-tile")

        live = spec.state is not TileState.MISSING
        if spec.kind is TileKind.SPLIT:
            left_btn = Gtk.Button()
            left_btn.set_relief(Gtk.ReliefStyle.NONE)
            left_btn.set_focus_on_click(False)
            left_btn.set_hexpand(True)
            left_btn.set_sensitive(live)
            left_btn.set_image(Gtk.Image.new_from_icon_name(spec.icon_name, Gtk.IconSize.MENU))
            left_btn.connect("clicked", self._on_tile_toggle, spec.id)

            sep = Gtk.Box()
            sep.get_style_context().add_class("pq-ctl-split-sep")

            right_btn = Gtk.Button()
            right_btn.set_relief(Gtk.ReliefStyle.NONE)
            right_btn.set_focus_on_click(False)
            right_btn.set_sensitive(live)
            right_btn.set_image(Gtk.Image.new_from_icon_name("pan-end-symbolic", Gtk.IconSize.MENU))
            right_btn.connect("clicked", self._on_tile_more, spec.id)

            btn_wrap.pack_start(left_btn, True, True, 0)
            btn_wrap.pack_start(sep, False, False, 0)
            btn_wrap.pack_start(right_btn, False, False, 0)
        elif spec.kind is TileKind.OPEN:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.set_hexpand(True)
            btn.set_sensitive(live)
            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            inner.set_halign(Gtk.Align.CENTER)
            inner.pack_start(
                Gtk.Image.new_from_icon_name(spec.icon_name, Gtk.IconSize.MENU),
                False,
                False,
                0,
            )
            inner.pack_start(
                Gtk.Image.new_from_icon_name("pan-end-symbolic", Gtk.IconSize.MENU),
                False,
                False,
                0,
            )
            btn.add(inner)
            btn.connect("clicked", self._on_tile_more, spec.id)
            btn_wrap.pack_start(btn, True, True, 0)
        else:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.set_hexpand(True)
            btn.set_sensitive(live)
            btn.set_image(Gtk.Image.new_from_icon_name(spec.icon_name, Gtk.IconSize.MENU))
            btn.connect("clicked", self._on_tile_toggle, spec.id)
            btn_wrap.pack_start(btn, True, True, 0)

        lbl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        lbl_row.set_halign(Gtk.Align.CENTER)
        name_lbl = Gtk.Label(label=spec.label)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_lbl.set_max_width_chars(12 if spec.suffix else 15)
        name_lbl.get_style_context().add_class(
            "pq-ctl-tile-lbl" if live else "pq-ctl-tile-lbl-dim"
        )
        lbl_row.pack_start(name_lbl, False, False, 0)
        if spec.suffix:
            suf_lbl = Gtk.Label(label=spec.suffix)
            suf_lbl.get_style_context().add_class(
                "pq-ctl-tile-lbl" if live else "pq-ctl-tile-lbl-dim"
            )
            lbl_row.pack_start(suf_lbl, False, False, 0)

        col.pack_start(btn_wrap, False, False, 0)
        col.pack_start(lbl_row, False, False, 0)
        return col

    def _update_detail(self, st: ControlsState, kind: DetailKind) -> None:
        self._detail_title.set_text(_detail_title(kind))
        link_text, _ = _detail_settings_link(kind)
        self._detail_link_btn.set_label(link_text)
        self._detail_rescan_btn.set_visible(kind in (DetailKind.WIFI, DetailKind.BLUETOOTH))

        if st.error:
            self._detail_err_lbl.set_text(st.error)
            self._detail_err_lbl.show()
        else:
            self._detail_err_lbl.hide()

        radio_val: Optional[bool] = None
        if kind is DetailKind.WIFI:
            radio_val = st.wifi
        elif kind is DetailKind.BLUETOOTH:
            radio_val = st.bluetooth
        self._updating_ui = True
        try:
            if radio_val is not None:
                self._detail_radio_sw.set_active(radio_val)
                self._detail_radio_sw.set_state(radio_val)
                self._detail_radio_sw.show()
            else:
                self._detail_radio_sw.hide()
        finally:
            self._updating_ui = False

        rows = self._build_detail_rows(kind, st)
        if not rows:
            self._detail_sig = None
            _clear_children(self._detail_rows_box)
            self._detail_scroll.hide()
            self._detail_empty_lbl.set_text(_detail_empty_text(kind, st))
            self._detail_empty_lbl.show()
            return

        self._detail_empty_lbl.hide()
        self._detail_scroll.show()
        # Exclude callable lambdas so unchanged rows keep their widgets alive across polls.
        sig = (
            kind,
            self._pending,
            tuple(
                (icon, title, sub, selected, ctrl_kind, bool(ctrl_val) if ctrl_kind == "switch" else ctrl_val)
                for icon, title, sub, selected, ctrl_kind, ctrl_val, _cb in rows
            ),
        )
        if sig == self._detail_sig:
            return
        self._detail_sig = sig

        _clear_children(self._detail_rows_box)

        for icon_name, title, sub, selected, ctrl_kind, ctrl_val, callback in rows:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.get_style_context().add_class(
                "pq-ctl-row-sel" if selected else "pq-ctl-row"
            )
            row.pack_start(
                Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU),
                False,
                False,
                0,
            )
            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            text_col.set_valign(Gtk.Align.CENTER)
            t_lbl = Gtk.Label(label=title)
            t_lbl.set_xalign(0.0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            t_lbl.get_style_context().add_class("pq-ctl-heading")
            text_col.pack_start(t_lbl, False, False, 0)
            if sub:
                s_lbl = Gtk.Label(label=sub)
                s_lbl.set_xalign(0.0)
                s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                s_lbl.get_style_context().add_class("pq-ctl-sub")
                text_col.pack_start(s_lbl, False, False, 0)
            row.pack_start(text_col, True, True, 0)

            if ctrl_kind == "button" and callback is not None:
                btn = Gtk.Button(label=str(ctrl_val))
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_focus_on_click(False)
                btn.get_style_context().add_class("pq-ctl-row-btn")
                btn.connect("clicked", lambda _b, cb=callback: cb())
                row.pack_end(btn, False, False, 0)
            elif ctrl_kind == "switch" and callback is not None:
                sw = Gtk.Switch()
                sw.set_active(bool(ctrl_val))
                sw.set_state(bool(ctrl_val))
                sw.set_valign(Gtk.Align.CENTER)
                sw.set_can_focus(False)
                sw.connect(
                    "state-set",
                    lambda _s, active, cb=callback: (
                        (cb(active) if not self._updating_ui else None),
                        False,
                    )[1],
                )
                row.pack_end(sw, False, False, 0)
            elif ctrl_kind == "pick" and callback is not None:
                if selected:
                    row.pack_end(
                        Gtk.Image.new_from_icon_name(
                            "object-select-symbolic", Gtk.IconSize.MENU
                        ),
                        False,
                        False,
                        0,
                    )
                btn = Gtk.Button()
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_focus_on_click(False)
                btn.get_style_context().add_class("pq-ctl-pick-btn")
                btn.add(row)
                btn.connect("clicked", lambda _b, cb=callback: cb())
                self._detail_rows_box.pack_start(btn, False, False, 0)
                continue

            self._detail_rows_box.pack_start(row, False, False, 0)

        self._detail_rows_box.show_all()

    def _build_detail_rows(
        self,
        kind: DetailKind,
        st: ControlsState,
    ) -> list[tuple[str, str, Optional[str], bool, str, Any, Optional[Callable[..., None]]]]:
        rows: list[
            tuple[str, str, Optional[str], bool, str, Any, Optional[Callable[..., None]]]
        ] = []
        if kind is DetailKind.WIFI:
            for net in st.networks:
                if self._pending == net.ssid:
                    sub = "Working on it…"
                elif net.connected and net.secure:
                    sub = "Connected, secured"
                elif net.connected:
                    sub = "Connected"
                elif net.secure:
                    sub = "Secured"
                else:
                    sub = "Open network"
                label = "Disconnect" if net.connected else "Connect"
                rows.append(
                    (
                        wifi_icon_name(net.bars, net.secure),
                        net.ssid,
                        sub,
                        net.connected,
                        "button",
                        label,
                        lambda n=net: self._on_wifi_row(n),
                    )
                )
        elif kind is DetailKind.BLUETOOTH:
            for dev in st.bt_devices:
                if self._pending == dev.address:
                    sub = "Working on it…"
                elif dev.connected and dev.battery is not None:
                    sub = f"Connected · {dev.battery}%"
                elif dev.connected:
                    sub = "Connected"
                else:
                    sub = "Paired"
                icon = "audio-headphones-symbolic" if dev.audio else "bluetooth-symbolic"
                if dev.audio:
                    label = "Disconnect" if dev.connected else "Connect"
                    cb: Optional[Callable[..., None]] = lambda d=dev: self._on_bt_row(d)
                    ctrl = "button"
                else:
                    label = ""
                    cb = None
                    ctrl = "none"
                rows.append((icon, dev.name, sub, dev.connected, ctrl, label, cb))
        elif kind is DetailKind.ACCESSIBILITY:
            items: tuple[tuple[AccessItem, str, str, Optional[bool]], ...] = (
                (AccessItem.MAGNIFIER, "zoom-in-symbolic", "Magnifier", st.access.magnifier),
                (AccessItem.SCREEN_READER, "audio-speakers-symbolic", "Screen reader", st.access.screen_reader),
                (AccessItem.STICKY_KEYS, "input-keyboard-symbolic", "Sticky keys", st.access.sticky_keys),
                (AccessItem.SLOW_KEYS, "input-keyboard-symbolic", "Slow keys", st.access.slow_keys),
                (AccessItem.BOUNCE_KEYS, "input-keyboard-symbolic", "Bounce keys", st.access.bounce_keys),
            )
            for item, icon, title, val in items:
                if val is None:
                    continue
                rows.append(
                    (
                        icon,
                        title,
                        None,
                        False,
                        "switch",
                        val,
                        lambda active, it=item: self._on_access_row(it, active),
                    )
                )
        elif kind is DetailKind.PROJECT and len(st.display_outputs) >= 2:
            for mode in ProjectMode:
                rows.append(
                    (
                        "video-display-symbolic",
                        mode.label,
                        None,
                        st.project is mode,
                        "pick",
                        None,
                        lambda m=mode: self._on_project_row(m),
                    )
                )
        return rows

    # --- UI callbacks ---

    def _on_slider_press(self, _widget: Gtk.Widget, _event: Any, ref: SliderRef) -> bool:
        val = self._current_slider_value(ref)
        self._dragging = (ref, val)
        return False

    def _on_slider_release(self, widget: Gtk.Scale, _event: Any, ref: SliderRef) -> bool:
        val = _clamp(widget.get_value(), 0.0, 1.0)
        self._dragging = None
        self._apply_slider(ref, val, done=True)
        return False

    def _on_slider_grab_broken(self, widget: Gtk.Scale, _event: Any, ref: SliderRef) -> bool:
        if self._dragging is not None and self._dragging[0] == ref:
            self._dragging = None
            self._apply_slider(ref, _clamp(widget.get_value(), 0.0, 1.0), done=True)
        return False

    def _on_slider_changed(self, widget: Gtk.Scale, ref: SliderRef) -> None:
        if self._updating_ui:
            return
        val = _clamp(widget.get_value(), 0.0, 1.0)
        is_dragging = self._dragging is not None and self._dragging[0] == ref
        if is_dragging:
            self._dragging = (ref, val)
        self._apply_slider(ref, val, done=(not is_dragging))

    def _current_slider_value(self, ref: SliderRef) -> float:
        st = self._state
        if st is None:
            return 0.0
        if ref.kind is SliderKind.VOLUME and st.volume is not None:
            return st.volume[0]
        if ref.kind is SliderKind.BRIGHTNESS and st.brightness is not None:
            return st.brightness
        if ref.kind is SliderKind.APP and ref.app_key:
            for app in st.apps:
                if app.key == ref.app_key:
                    return app.level
        return 0.0

    def _apply_slider(self, ref: SliderRef, value: float, *, done: bool) -> None:
        st = self._state
        if st is None:
            return
        work: Optional[Callable[[], Optional[str]]] = None
        if ref.kind is SliderKind.VOLUME and st.volume is not None:
            muted = st.volume[1] and value <= 0.0
            st.volume = (value, muted)
            self._vol_pct.set_text(_format_percent(value))
            self._vol_mute_icon.set_from_icon_name(
                volume_icon_name(value, muted), Gtk.IconSize.MENU
            )
            mute_ctx = self._vol_mute_btn.get_style_context()
            scale_ctx = self._vol_scale.get_style_context()
            if muted:
                mute_ctx.remove_class("pq-ctl-round-btn")
                mute_ctx.add_class("pq-ctl-round-muted")
                scale_ctx.add_class("pq-ctl-muted")
            else:
                mute_ctx.remove_class("pq-ctl-round-muted")
                mute_ctx.add_class("pq-ctl-round-btn")
                scale_ctx.remove_class("pq-ctl-muted")
            work = lambda v=value: (_set_volume(v), None)[1]
        elif ref.kind is SliderKind.BRIGHTNESS and st.screens:
            with self._lock:
                idx = self._screen_index % len(st.screens)
            screen = st.screens[idx]
            st.brightness = value
            st.screens[idx] = replace(screen, level=value)
            txt = _format_percent(value)
            self._br_pct_top.set_text(txt)
            self._br_pct_row.set_text(txt)
            work = lambda sc=screen, v=value: (_set_brightness(sc, v), None)[1]
        elif ref.kind is SliderKind.APP and ref.app_key:
            for idx, app in enumerate(st.apps):
                if app.key == ref.app_key:
                    new_muted = app.muted and value <= 0.0
                    st.apps[idx] = replace(app, level=value, muted=new_muted)
                    mute_img = self._app_mute_icons.get(app.key)
                    if mute_img is not None:
                        mute_img.set_from_icon_name(
                            volume_icon_name(value, new_muted), Gtk.IconSize.MENU
                        )
                    scale = self._app_scales.get(app.key)
                    if scale is not None:
                        s_ctx = scale.get_style_context()
                        if new_muted:
                            s_ctx.add_class("pq-ctl-muted")
                        else:
                            s_ctx.remove_class("pq-ctl-muted")
                    work = lambda key=app.key, v=value: (_set_app_volume(key, v), None)[1]
                    break

        if work is None:
            return
        now = _now_ms()
        if should_send(self._last_send_ms, now, done):
            self._last_send_ms = None if done else now
            self._dispatch_action(work)

    def _on_speaker_mute(self, _button: Gtk.Button) -> None:
        st = self._state
        if st is None or st.volume is None:
            return
        level, muted = st.volume
        new_muted = not muted
        st.volume = (level, new_muted)
        self._dispatch_action(lambda m=new_muted: (_set_speaker_mute(m), None)[1])
        self._refresh_ui()

    def _on_toggle_outputs(self, _button: Gtk.Button) -> None:
        self._outputs_open = not self._outputs_open
        self._apps_open = False
        self._outputs_sig = None
        self._refresh_ui()

    def _on_pick_output(self, _button: Gtk.Button, sink_id: str) -> None:
        self._outputs_open = False
        if self._state is not None:
            self._state.outputs = [
                replace(o, default=(o.id == sink_id)) for o in self._state.outputs
            ]
        self._dispatch_action(lambda sid=sink_id: (_set_output_device(sid), None)[1])
        self._refresh_ui()

    def _on_toggle_apps(self, _button: Gtk.Button) -> None:
        self._apps_open = not self._apps_open
        self._outputs_open = False
        self._apps_sig = None
        self._refresh_ui()

    def _on_app_mute(self, _button: Gtk.Button, app_key: str) -> None:
        st = self._state
        if st is None:
            return
        for idx, app in enumerate(st.apps):
            if app.key == app_key:
                new_muted = not app.muted
                st.apps[idx] = replace(app, muted=new_muted)
                self._dispatch_action(lambda k=app.key, m=new_muted: (_set_app_mute(k, m), None)[1])
                self._refresh_ui()
                return

    def _on_switch_screen(self, _button: Gtk.Button) -> None:
        st = self._state
        if st is None or len(st.screens) <= 1:
            return
        with self._lock:
            self._screen_index = (self._screen_index + 1) % len(st.screens)
            idx = self._screen_index
        st.screen_index = idx
        chosen = st.screens[idx]
        st.brightness = chosen.level
        st.screen_label = chosen.label
        self._refresh_ui()

    def _on_tile_toggle(self, _button: Gtk.Button, tile_id: TileId) -> None:
        st = self._state
        if st is None:
            return
        if tile_id is TileId.WIFI and st.wifi is not None:
            nxt = not st.wifi
            st.wifi = nxt
            if not nxt:
                st.networks = []
                st.wifi_name = None
            self._dispatch_action(lambda v=nxt: (_set_wifi(v), None)[1])
        elif tile_id is TileId.BLUETOOTH and st.bluetooth is not None:
            nxt = not st.bluetooth
            st.bluetooth = nxt
            if not nxt:
                st.bt_connected = None
                st.bt_devices = []
            self._dispatch_action(lambda v=nxt: (_set_bluetooth(v), None)[1])
        elif tile_id is TileId.AIRPLANE and st.airplane is not None:
            nxt = not st.airplane
            st.airplane = nxt
            if nxt:
                if st.wifi is not None:
                    st.wifi = False
                    st.wifi_name = None
                    st.networks = []
                if st.bluetooth is not None:
                    st.bluetooth = False
                    st.bt_connected = None
                    st.bt_devices = []
            self._dispatch_action(lambda v=nxt: (_set_airplane(v), None)[1])
        elif tile_id is TileId.ENERGY_SAVER and st.energy_saver is not None:
            nxt = not st.energy_saver
            st.energy_saver = nxt
            self._dispatch_action(lambda v=nxt: (_set_energy_saver(v), None)[1])
        elif tile_id is TileId.NIGHT_LIGHT and st.night_light is not None:
            nxt = not st.night_light
            st.night_light = nxt
            st.error = None
            with self._lock:
                self._night_redshift_on = nxt
            self._dispatch_action(lambda v=nxt: _set_night_light(v))
        elif tile_id is TileId.MIC and st.mic_muted is not None:
            nxt_muted = not st.mic_muted
            st.mic_muted = nxt_muted
            self._dispatch_action(lambda m=nxt_muted: (_set_mic_mute(m), None)[1])
        self._refresh_ui()

    def _on_tile_more(self, _button: Gtk.Button, tile_id: TileId) -> None:
        kind = detail_kind_of(tile_id)
        if kind is None:
            return
        with self._lock:
            self._detail = kind
            self._detail_opened_at = time.monotonic()
            self._rescan_requested = (kind is DetailKind.WIFI)
        if self._state is not None and kind in (DetailKind.WIFI, DetailKind.BLUETOOTH):
            self._state.list_ready = False
            self._state.list_slow = False
            self._state.error = None
        self._detail_sig = None
        self._pending = None
        self._refresh_ui()
        self._wake_service()

    def _on_detail_back(self, _button: Gtk.Button) -> None:
        with self._lock:
            self._detail = None
            self._rescan_requested = False
        self._detail_sig = None
        self._pending = None
        self._refresh_ui()
        self._wake_service()

    def _on_detail_rescan(self, _button: Gtk.Button) -> None:
        with self._lock:
            self._rescan_requested = True
            self._detail_opened_at = time.monotonic()
        if self._state is not None:
            self._state.list_ready = False
            self._state.list_slow = False
            self._state.error = None
        self._detail_sig = None
        self._refresh_ui()
        self._wake_service()

    def _on_detail_radio_switch(self, _switch: Gtk.Switch, active: bool) -> bool:
        if self._updating_ui or self._state is None:
            return False
        if self._detail is DetailKind.WIFI:
            self._state.wifi = active
            self._state.error = None
            if active:
                self._state.list_ready = False
                with self._lock:
                    self._rescan_requested = True
            else:
                self._state.networks = []
                self._state.wifi_name = None
                self._state.list_ready = True
                self._state.list_slow = False
            self._detail_sig = None
            self._dispatch_action(lambda v=active: (_set_wifi(v), None)[1])
            self._refresh_ui()
        elif self._detail is DetailKind.BLUETOOTH:
            self._state.bluetooth = active
            self._state.error = None
            if active:
                self._state.list_ready = False
                self._state.list_slow = False
                with self._lock:
                    self._detail_opened_at = time.monotonic()
            else:
                self._state.bt_devices = []
                self._state.bt_connected = None
                self._state.list_ready = True
                self._state.list_slow = False
            self._detail_sig = None
            self._dispatch_action(lambda v=active: (_set_bluetooth(v), None)[1])
            self._refresh_ui()
        return False

    def _on_detail_more_settings(self, _button: Gtk.Button) -> None:
        if self._detail is None:
            return
        _, page = _detail_settings_link(self._detail)
        _open_system_settings(page)
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _on_open_settings(self, _button: Gtk.Button) -> None:
        _open_system_settings("")
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _on_wifi_row(self, net: WifiNet) -> None:
        self._pending = net.ssid
        if self._state is not None:
            self._state.error = None
        if net.connected:
            iface = net.iface or (self._state.wifi_iface if self._state else "") or ""
            self._dispatch_action(lambda i=iface: (_disconnect_wifi(i), None)[1])
        else:
            self._dispatch_action(lambda s=net.ssid: _connect_wifi(s))
        self._refresh_ui()

    def _on_bt_row(self, dev: BtDevice) -> None:
        self._pending = dev.address
        if self._state is not None:
            self._state.error = None
        want = not dev.connected
        self._dispatch_action(lambda addr=dev.address, c=want: _set_bt_connection(addr, c))
        self._refresh_ui()

    def _on_access_row(self, item: AccessItem, active: bool) -> None:
        if self._state is not None:
            self._state.access = replace(self._state.access, **{item.value: active})
        self._dispatch_action(lambda it=item, v=active: (_set_access_item(it, v), None)[1])

    def _on_project_row(self, mode: ProjectMode) -> None:
        if self._state is None:
            return
        outputs = list(self._state.display_outputs)
        self._state.project = mode
        self._dispatch_action(lambda m=mode, out=outputs: (_apply_project_mode(m, out), None)[1])
        self._refresh_ui()

    def _on_pick_page(self, _button: Gtk.Button, page_idx: int) -> None:
        self._page = page_idx
        self._tiles_sig = None
        self._refresh_ui()

    def _on_tiles_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        if self._state is None:
            return False
        n_pages = max(1, (len(build_tiles(self._state)) + TILES_PER_PAGE - 1) // TILES_PER_PAGE)
        if n_pages <= 1:
            return False
        if event.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            nxt = min(n_pages - 1, self._page + 1)
        elif event.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            nxt = max(0, self._page - 1)
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if not ok or abs(dy) < 0.2:
                return False
            nxt = min(n_pages - 1, self._page + 1) if dy > 0 else max(0, self._page - 1)
        else:
            return False
        if nxt != self._page:
            self._page = nxt
            self._tiles_sig = None
            self._refresh_ui()
        return True
