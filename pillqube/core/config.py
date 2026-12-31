"""Configuration types, defaults, strict TOML parsing, and live-reload holder."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from pathlib import Path
import re
import threading
from typing import Any, Callable, Optional, TypeVar

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

from pillqube.core.constants import (
    CLOSED_CLOCK_SIZE_MAX,
    CLOSED_CLOCK_SIZE_MIN,
    CONFIG_FILE,
    DEFAULT_PANELS,
    LATER_PANELS,
    OPACITY_MAX,
    OPACITY_MIN,
    PANELS_VERSION,
    PanelId,
    TOP_MARGIN_PX,
)

WALLPAPER_THEME = "wallpaper"
CLOSED_W = 200.0
CLOSED_H = 34.0
DEFAULT_EXPANDED_W = 560.0
DEFAULT_EXPANDED_H = 260.0
DEFAULT_LANGUAGE = "system"

_VALID_PANEL_IDS: frozenset[str] = frozenset(p.value for p in PanelId)
_PANEL_ORDER: list[str] = [p.value for p in PanelId]
_HEX_COLOUR_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "super": "super",
    "meta": "super",
    "win": "super",
}
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "super")


class ConfigError(ValueError):
    """Raised when config.toml contains invalid syntax, types, or unknown keys."""

    def __init__(self, message: str, line: Optional[int] = None) -> None:
        self.line = line
        self.message = message
        full = (
            f"config.toml line {line}: {message}"
            if line is not None
            else f"config.toml: {message}"
        )
        super().__init__(full)


@dataclass(frozen=True)
class Rgba:
    """RGBA colour parsed from ``#RRGGBB`` or ``#RRGGBBAA``."""

    r: int
    g: int
    b: int
    a: int = 255

    @classmethod
    def parse(cls, value: str, line: Optional[int] = None) -> Rgba:
        if not isinstance(value, str) or not _HEX_COLOUR_RE.match(value):
            raise ConfigError(
                f'invalid colour {value!r}, expected "#RRGGBB" or "#RRGGBBAA"',
                line=line,
            )
        hex_part = value[1:]
        r = int(hex_part[0:2], 16)
        g = int(hex_part[2:4], 16)
        b = int(hex_part[4:6], 16)
        a = int(hex_part[6:8], 16) if len(hex_part) == 8 else 255
        return cls(r, g, b, a)

    def to_css(self) -> str:
        """Return a GTK 3 CSS ``rgba(...)`` string."""
        alpha = round(self.a / 255.0, 4)
        return f"rgba({self.r}, {self.g}, {self.b}, {alpha})"

    def to_hex(self, include_alpha: bool = True) -> str:
        """Return ``#RRGGBBAA`` (or ``#RRGGBB`` when ``include_alpha=False``)."""
        if include_alpha:
            return f"#{self.r:02X}{self.g:02X}{self.b:02X}{self.a:02X}"
        return f"#{self.r:02X}{self.g:02X}{self.b:02X}"


class FollowMode(str, Enum):
    FOLLOW = "follow"
    PRIMARY = "primary"
    OTHER = "other"
    FIXED = "fixed"


class Shape(str, Enum):
    FLOATING = "floating"
    HANGING = "hanging"


class OpenOn(str, Enum):
    HOVER = "hover"
    CLICK = "click"


class Idle(str, Enum):
    CLOCK = "clock"
    LINE = "line"
    PILL = "pill"
    HIDDEN = "hidden"


class ClockDate(str, Enum):
    NONE = "none"
    WEEKDAY = "weekday"
    DAY = "day"
    SHORT = "short"
    ISO = "iso"


class Dodge(str, Enum):
    SLIM = "slim"
    OFF = "off"


class Backdrop(str, Enum):
    GLASS = "glass"
    SOLID = "solid"


class SortBy(str, Enum):
    CPU = "cpu"
    MEMORY = "memory"


class VerticalAlign(str, Enum):
    CENTRE = "centre"
    TOP = "top"


class BarMonitors(str, Enum):
    ALL = "all"
    PRIMARY = "primary"


class BarEdge(str, Enum):
    AUTO = "auto"
    BOTTOM = "bottom"
    TOP = "top"
    LEFT = "left"
    RIGHT = "right"


class BarHide(str, Enum):
    OFF = "off"
    MAXIMIZED = "maximized"
    ALWAYS = "always"


class BatteryOpens(str, Enum):
    ISLAND = "island"
    SYSTEM = "system"


class Opens(str, Enum):
    SYSTEM = "system"
    PILLQUBE = "pillqube"


class BarWidth(str, Enum):
    FIT = "fit"
    FULL = "full"
    MAXIMIZED = "maximized"


class QuickButton(str, Enum):
    AUTO = "auto"
    ALWAYS = "always"
    NEVER = "never"

    def shows(self, has_battery: bool) -> bool:
        if self is QuickButton.AUTO:
            return not has_battery
        return self is QuickButton.ALWAYS


class StartLogo(str, Enum):
    ACCENT = "accent"
    SYSTEM = "system"


class BarSpeed(str, Enum):
    CALM = "calm"
    NORMAL = "normal"
    QUICK = "quick"

    def pace(self) -> float:
        if self is BarSpeed.CALM:
            return 1.5
        if self is BarSpeed.QUICK:
            return 0.6
        return 1.0


class BarApps(str, Enum):
    ALL = "all"
    SCREEN = "screen"
    OPEN = "open"


class BarShape(str, Enum):
    NOTCH = "notch"
    ISLAND = "island"


class StatusItem(str, Enum):
    TRAY = "tray"
    MIC = "mic"
    NETWORK = "network"
    SOUND = "sound"
    LANGUAGE = "language"
    BATTERY = "battery"
    QUICK = "quick"
    CLOCK = "clock"


DEFAULT_STATUS_ORDER: tuple[StatusItem, ...] = (
    StatusItem.TRAY,
    StatusItem.MIC,
    StatusItem.LANGUAGE,
    StatusItem.NETWORK,
    StatusItem.SOUND,
    StatusItem.QUICK,
    StatusItem.BATTERY,
    StatusItem.CLOCK,
)


class TempUnit(str, Enum):
    AUTO = "auto"
    CELSIUS = "celsius"
    FAHRENHEIT = "fahrenheit"


class KeepTime(str, Enum):
    TWO_WEEKS = "2 weeks"
    THREE_MONTHS = "3 months"
    ONE_YEAR = "1 year"
    TWO_YEARS = "2 years"

    def days(self) -> int:
        return {
            KeepTime.TWO_WEEKS: 14,
            KeepTime.THREE_MONTHS: 92,
            KeepTime.ONE_YEAR: 366,
            KeepTime.TWO_YEARS: 731,
        }[self]


def normalize_status_order(configured: list[StatusItem]) -> list[StatusItem]:
    """Keep the first mention of each item, then append any omitted items."""
    order: list[StatusItem] = []
    for item in (*configured, *DEFAULT_STATUS_ORDER):
        if item not in order:
            order.append(item)
    return order


def normalize_hotkey(value: str, line: Optional[int] = None) -> str:
    """Validate and normalize a hotkey string (or ``'off'``)."""
    if not isinstance(value, str):
        raise ConfigError(f"expected hotkey string, got {type(value).__name__}", line=line)
    cleaned = value.strip().lower()
    if not cleaned or cleaned == "off":
        return "off"

    parts = [part.strip() for part in cleaned.split("+")]
    if any(not part for part in parts):
        raise ConfigError(f"invalid hotkey {value!r}", line=line)

    mods: list[str] = []
    key: Optional[str] = None
    for part in parts:
        canonical_mod = _MODIFIER_ALIASES.get(part)
        if canonical_mod is not None:
            if canonical_mod not in mods:
                mods.append(canonical_mod)
        elif key is None:
            key = part
        else:
            raise ConfigError(f"invalid hotkey {value!r}: multiple non-modifier keys", line=line)

    if key is None:
        raise ConfigError(f"invalid hotkey {value!r}: missing main key", line=line)

    ordered_mods = [m for m in _MODIFIER_ORDER if m in mods]
    return "+".join((*ordered_mods, key))


_DEFAULT_ACCENT = Rgba(0x2B, 0xE4, 0xEA, 0xFF)
_WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)
_WHITE_DIM = Rgba(0xFF, 0xFF, 0xFF, 0x99)
_INK = Rgba(0x1C, 0x1C, 0x1E, 0xFF)
_INK_DIM = Rgba(0x1C, 0x1C, 0x1E, 0x99)


@dataclass
class Theme:
    backdrop: Backdrop = Backdrop.GLASS
    tint: Rgba = field(default_factory=lambda: Rgba(0x1C, 0x1C, 0x1E, 0x80))
    text: Rgba = _WHITE
    subtext: Rgba = _WHITE_DIM
    accent: Rgba = _DEFAULT_ACCENT
    chosen: bool = False  # True when opacity was explicitly set by user config

    def opacity(self) -> float:
        return round(self.tint.a / 2.55)

    def with_opacity(self, percent: float) -> Theme:
        clamped = max(float(OPACITY_MIN), min(float(OPACITY_MAX), float(percent)))
        alpha = max(0, min(255, round(clamped * 2.55)))
        backdrop = Backdrop.SOLID if alpha == 255 else Backdrop.GLASS
        return Theme(
            backdrop=backdrop,
            tint=Rgba(self.tint.r, self.tint.g, self.tint.b, alpha),
            text=self.text,
            subtext=self.subtext,
            accent=self.accent,
            chosen=True,
        )

    def with_accent(self, accent: Rgba) -> Theme:
        return Theme(
            backdrop=self.backdrop,
            tint=self.tint,
            text=self.text,
            subtext=self.subtext,
            accent=accent,
            chosen=self.chosen,
        )


_theme_lock = threading.Lock()
_wallpaper_theme_state: Optional[Theme] = None
_system_accent_state: Optional[Rgba] = None


def set_wallpaper_theme(theme: Theme) -> bool:
    """Cache colours extracted from the desktop wallpaper; return True if changed."""
    global _wallpaper_theme_state
    with _theme_lock:
        changed = _wallpaper_theme_state != theme
        _wallpaper_theme_state = theme
        return changed


def _get_wallpaper_theme() -> Theme:
    with _theme_lock:
        return _wallpaper_theme_state if _wallpaper_theme_state is not None else Theme()


def set_system_accent(accent: Optional[Rgba]) -> bool:
    """Cache the desktop accent colour; return True if changed."""
    global _system_accent_state
    with _theme_lock:
        changed = _system_accent_state != accent
        _system_accent_state = accent
        return changed


def _get_system_accent() -> Optional[Rgba]:
    with _theme_lock:
        return _system_accent_state


def _builtin_themes() -> list[tuple[str, Theme]]:
    def solid(r: int, g: int, b: int) -> Theme:
        return Theme(backdrop=Backdrop.SOLID, tint=Rgba(r, g, b, 0xFF))

    def glass(r: int, g: int, b: int, accent: Rgba) -> Theme:
        return Theme(tint=Rgba(r, g, b, 0xB8), accent=accent)

    return [
        (WALLPAPER_THEME, _get_wallpaper_theme()),
        ("glass", Theme()),
        ("mono", glass(0x1C, 0x1C, 0x1E, Rgba(0xE5, 0xE5, 0xEA, 0xFF))),
        ("black", solid(0x00, 0x00, 0x00)),
        ("graphite", solid(0x2B, 0x2B, 0x2E)),
        (
            "light",
            Theme(
                backdrop=Backdrop.GLASS,
                tint=Rgba(0xF2, 0xF2, 0xF7, 0xB3),
                text=_INK,
                subtext=_INK_DIM,
                accent=_DEFAULT_ACCENT,
            ),
        ),
        ("ocean", glass(0x0B, 0x25, 0x3B, Rgba(0x66, 0xCC, 0xFF, 0xFF))),
        ("forest", glass(0x0F, 0x29, 0x1C, Rgba(0x83, 0xE3, 0xA2, 0xFF))),
        ("sunset", glass(0x35, 0x18, 0x14, Rgba(0xFF, 0xA5, 0x6E, 0xFF))),
        ("rose", glass(0x34, 0x13, 0x28, Rgba(0xFF, 0x98, 0xC8, 0xFF))),
        ("violet", glass(0x22, 0x18, 0x3A, Rgba(0xBE, 0xA6, 0xFF, 0xFF))),
    ]


@dataclass
class GeneralCfg:
    start_at_login: bool = True
    check_updates: bool = False  # Off by default: no background network requests unasked
    show_tray_icon: bool = True
    follow: FollowMode = FollowMode.FOLLOW
    fixed_monitor: Optional[str] = None
    language: str = DEFAULT_LANGUAGE
    system_accent: bool = False
    alt_tab: Opens = Opens.SYSTEM


@dataclass
class IslandCfg:
    shape: Shape = Shape.HANGING
    collapsed_w: float = CLOSED_W
    collapsed_h: float = CLOSED_H
    expanded_w: float = DEFAULT_EXPANDED_W
    expanded_h: float = DEFAULT_EXPANDED_H
    radius_collapsed: float = 17.0
    radius_expanded: float = 28.0
    top_offset: float = float(TOP_MARGIN_PX)
    collapse_delay_ms: int = 350
    open_on: OpenOn = OpenOn.HOVER
    key: str = "off"
    hover_delay_ms: int = 250
    hide_in_fullscreen: bool = True
    fullscreen_clock: bool = False
    dodge: Dodge = Dodge.SLIM
    idle: Idle = Idle.CLOCK
    clock_date: ClockDate = ClockDate.DAY
    slim_w: float = 120.0
    slim_h: float = 6.0
    solid: bool = False
    opacity: Optional[float] = None
    music_line: bool = False
    music_title: bool = False
    reserve: bool = False
    clock_size: float = float(CLOSED_CLOCK_SIZE_MIN)

    def clock_scale(self) -> float:
        lo = float(CLOSED_CLOCK_SIZE_MIN)
        hi = float(CLOSED_CLOCK_SIZE_MAX)
        return max(lo, min(hi, self.clock_size)) / 100.0


@dataclass
class PopupsCfg:
    volume: bool = True
    mic: bool = True
    caps_lock: bool = True
    brightness: bool = True
    bluetooth: bool = True
    bluetooth_gone: bool = False
    notifications: bool = True
    wifi: bool = False
    duration_ms: int = 1500


@dataclass
class MusicCfg:
    lyrics: bool = False  # Network feature; off by default
    closed_lyrics: bool = False
    pin_closed_lyrics: bool = False
    tint: bool = False
    player: str = ""
    icons_only: bool = False
    clock: bool = False


@dataclass
class AiApp:
    name: str = ""
    target: str = ""


@dataclass
class AiCfg:
    hidden: list[str] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    apps: list[AiApp] = field(default_factory=list)


@dataclass
class CalendarCfg:
    notes: bool = True


@dataclass
class ClipboardCfg:
    enabled: bool = True
    max_items: int = 200
    capture_private: bool = False  # Off by default until keyring sealing is configured
    paste_on_click: bool = True
    skip_apps: list[str] = field(default_factory=list)


@dataclass
class NotificationsCfg:
    enabled: bool = True
    muted_apps: list[str] = field(default_factory=list)
    without_banners: bool = False


@dataclass
class TaskbarCfg:
    enabled: bool = False
    preview: bool = False
    monitors: BarMonitors = BarMonitors.ALL
    shape: BarShape = BarShape.NOTCH
    edge: BarEdge = BarEdge.AUTO
    autohide: bool = True
    under: bool = False
    hide: BarHide = BarHide.MAXIMIZED
    show_on_notification: bool = False
    apps: BarApps = BarApps.ALL
    tray: BarMonitors = BarMonitors.PRIMARY
    compact_status_icons: bool = False
    badges: bool = True
    zoom: bool = True
    highlight: bool = True
    speed: BarSpeed = BarSpeed.NORMAL
    vertical_align: VerticalAlign = VerticalAlign.CENTRE
    trash: bool = False
    desktop: bool = False
    desktop_line: bool = True
    search: bool = True
    mic: bool = True
    network: bool = True
    net_speed: bool = False
    sound: bool = True
    show_battery: bool = True
    quick: QuickButton = QuickButton.AUTO
    battery: BatteryOpens = BatteryOpens.ISLAND
    language: bool = True
    ime: bool = False
    start_logo: StartLogo = StartLogo.ACCENT
    start: bool = True
    start_opens: Opens = Opens.SYSTEM
    search_opens: Opens = Opens.SYSTEM
    super_keys: bool = True
    start_pinned: Optional[list[str]] = None
    width: BarWidth = BarWidth.FIT
    clock: bool = False
    wheel_volume: bool = False
    middle_close: bool = False
    height: float = 48.0
    gap: float = 8.0
    icons: float = 100.0
    pinned: Optional[list[str]] = None
    system_pins: Optional[list[str]] = None
    tray_order: list[str] = field(default_factory=list)
    tray_shown: list[str] = field(default_factory=list)
    tray_hidden: list[str] = field(default_factory=list)
    status_order: list[StatusItem] = field(default_factory=list)

    def hiding(self) -> BarHide:
        return self.hide if self.autohide else BarHide.OFF

    def keeps_room(self) -> bool:
        return self.hiding() is BarHide.OFF and not self.under

    def height_px(self) -> float:
        return max(32.0, min(72.0, self.height))

    def icon_scale(self) -> float:
        return max(100.0, min(150.0, self.icons)) / 100.0

    def gap_px(self) -> float:
        if self.shape is BarShape.NOTCH:
            return 0.0
        return max(0.0, min(24.0, self.gap))


@dataclass
class TaskMgrCfg:
    rows: int = 8
    sort: SortBy = SortBy.CPU


@dataclass
class ScreenTimeCfg:
    keep: KeepTime = KeepTime.TWO_WEEKS


@dataclass
class WidgetsCfg:
    place: str = ""
    units: TempUnit = TempUnit.AUTO


@dataclass
class WallpapersCfg:
    daily: bool = False
    section: str = ""  # Stored under TOML key "from"

    def active_section(self) -> Optional[str]:
        return self.section if (self.daily and self.section) else None


@dataclass
class PreviewCfg:
    enabled: bool = True


@dataclass
class SearchCfg:
    key: str = "alt+space"
    new_window: list[str] = field(default_factory=list)


@dataclass
class ScreenshotsCfg:
    key: str = "ctrl+printscreen"
    copy: bool = True


def with_panel(panels: list[str], name: str) -> list[str]:
    """Insert ``name`` after its nearest preceding tab in ``PanelId`` order."""
    out = [p for p in panels if p != name]
    try:
        idx = _PANEL_ORDER.index(name)
    except ValueError:
        out.append(name)
        return out

    insert_at = 0
    for prev_name in reversed(_PANEL_ORDER[:idx]):
        if prev_name in out:
            insert_at = out.index(prev_name) + 1
            break
    out.insert(insert_at, name)
    return out


def _default_themes() -> dict[str, Theme]:
    return {name: theme for name, theme in _builtin_themes()}


@dataclass
class Config:
    general: GeneralCfg = field(default_factory=GeneralCfg)
    island: IslandCfg = field(default_factory=IslandCfg)
    theme: str = "glass"
    themes: dict[str, Theme] = field(default_factory=_default_themes)
    panels: list[str] = field(default_factory=lambda: [p.value for p in DEFAULT_PANELS])
    panels_version: int = 0
    popups: PopupsCfg = field(default_factory=PopupsCfg)
    music: MusicCfg = field(default_factory=MusicCfg)
    calendar: CalendarCfg = field(default_factory=CalendarCfg)
    clipboard: ClipboardCfg = field(default_factory=ClipboardCfg)
    notifications: NotificationsCfg = field(default_factory=NotificationsCfg)
    taskmgr: TaskMgrCfg = field(default_factory=TaskMgrCfg)
    screentime: ScreenTimeCfg = field(default_factory=ScreenTimeCfg)
    taskbar: TaskbarCfg = field(default_factory=TaskbarCfg)
    widgets: WidgetsCfg = field(default_factory=WidgetsCfg)
    wallpapers: WallpapersCfg = field(default_factory=WallpapersCfg)
    search: SearchCfg = field(default_factory=SearchCfg)
    preview: PreviewCfg = field(default_factory=PreviewCfg)
    screenshots: ScreenshotsCfg = field(default_factory=ScreenshotsCfg)
    ai: AiCfg = field(default_factory=AiCfg)

    def ensure_builtin_themes(self) -> None:
        for name, theme in _builtin_themes():
            self.themes.setdefault(name, theme)

    def theme_names(self) -> list[str]:
        builtins = [name for name, _ in _builtin_themes()]
        custom = sorted(name for name in self.themes if name not in builtins)
        return [*builtins, *custom]

    def add_later_panels(self) -> None:
        """Append panels introduced after ``panels_version`` to non-empty custom lists."""
        if not self.panels or self.panels_version >= PANELS_VERSION:
            return
        existing_lower = {p.lower() for p in self.panels}
        for entry in LATER_PANELS:
            name = entry.value if isinstance(entry, PanelId) else str(entry)
            if name.lower() not in existing_lower:
                self.panels = with_panel(self.panels, name)
                existing_lower.add(name.lower())

    def active_theme(self) -> Theme:
        if self.theme in self.themes:
            return self.themes[self.theme]
        return self.themes.get("glass", Theme())


# --- Strict TOML validation helpers ---

E = TypeVar("E", bound=Enum)


def _find_key_line(text: str, section: str, key: str) -> Optional[int]:
    """Best-effort line lookup for reporting unknown keys or invalid values."""
    current = ""
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[["):
            end = stripped.find("]]")
            if end != -1:
                current = stripped[2:end].strip()
            continue
        if stripped.startswith("["):
            end = stripped.find("]")
            if end != -1:
                current = stripped[1:end].strip()
            continue
        if current == section and "=" in stripped:
            lhs = stripped.split("=", 1)[0].strip().strip('"').strip("'")
            if lhs == key:
                return lineno
    return None


def _reject_unknown_keys(
    table: dict[str, Any], allowed: set[str], section: str, text: str
) -> None:
    for key in table:
        if key not in allowed:
            line = _find_key_line(text, section, key)
            label = f"{section}.{key}" if section else key
            raise ConfigError(f"unknown key {label!r}", line=line)


def _expect_table(val: Any, name: str, section: str, key: str, text: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ConfigError(
            f"{name} must be a table, got {type(val).__name__}",
            line=_find_key_line(text, section, key),
        )
    return val


def _expect_bool(val: Any, section: str, key: str, text: str) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(
            f"{key} must be true or false, got {type(val).__name__}",
            line=_find_key_line(text, section, key),
        )
    return val


def _expect_int(
    val: Any,
    section: str,
    key: str,
    text: str,
    min_value: Optional[int] = None,
) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(
            f"{key} must be an integer, got {type(val).__name__}",
            line=_find_key_line(text, section, key),
        )
    if min_value is not None and val < min_value:
        raise ConfigError(
            f"{key} must be >= {min_value}, got {val}",
            line=_find_key_line(text, section, key),
        )
    return val


def _expect_float(val: Any, section: str, key: str, text: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(
            f"{key} must be a number, got {type(val).__name__}",
            line=_find_key_line(text, section, key),
        )
    result = float(val)
    if math.isnan(result) or math.isinf(result):
        raise ConfigError(f"{key} must be a finite number", line=_find_key_line(text, section, key))
    return result


def _expect_str(val: Any, section: str, key: str, text: str) -> str:
    if not isinstance(val, str):
        raise ConfigError(
            f"{key} must be a string, got {type(val).__name__}",
            line=_find_key_line(text, section, key),
        )
    return val


def _expect_str_list(val: Any, section: str, key: str, text: str) -> list[str]:
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigError(
            f"{key} must be a list of strings",
            line=_find_key_line(text, section, key),
        )
    return list(val)


def _expect_enum(val: Any, enum_cls: type[E], section: str, key: str, text: str) -> E:
    raw = _expect_str(val, section, key, text)
    try:
        return enum_cls(raw)
    except ValueError:
        valid = ", ".join(repr(member.value) for member in enum_cls)
        raise ConfigError(
            f"invalid value {raw!r} for {key}; expected one of {valid}",
            line=_find_key_line(text, section, key),
        ) from None


def _apply_fields(
    target: Any,
    table: dict[str, Any],
    section: str,
    text: str,
    parsers: dict[str, Callable[[Any], Any]],
    renames: Optional[dict[str, str]] = None,
) -> None:
    _reject_unknown_keys(table, set(parsers), section, text)
    remap = renames or {}
    for key, raw_val in table.items():
        attr = remap.get(key, key)
        setattr(target, attr, parsers[key](raw_val))


def _parse_theme_table(table: dict[str, Any], section: str, text: str) -> Theme:
    theme = Theme()
    _apply_fields(
        theme,
        table,
        section,
        text,
        {
            "backdrop": lambda v: _expect_enum(v, Backdrop, section, "backdrop", text),
            "tint": lambda v: Rgba.parse(
                _expect_str(v, section, "tint", text),
                line=_find_key_line(text, section, "tint"),
            ),
            "text": lambda v: Rgba.parse(
                _expect_str(v, section, "text", text),
                line=_find_key_line(text, section, "text"),
            ),
            "subtext": lambda v: Rgba.parse(
                _expect_str(v, section, "subtext", text),
                line=_find_key_line(text, section, "subtext"),
            ),
            "accent": lambda v: Rgba.parse(
                _expect_str(v, section, "accent", text),
                line=_find_key_line(text, section, "accent"),
            ),
        },
    )
    return theme


def _parse_ai_apps(val: Any, text: str) -> list[AiApp]:
    if not isinstance(val, list):
        raise ConfigError(
            "ai.apps must be a list of tables",
            line=_find_key_line(text, "ai", "apps"),
        )
    apps: list[AiApp] = []
    for item in val:
        table = _expect_table(item, "ai.apps entry", "ai.apps", "name", text)
        app_entry = AiApp()
        _apply_fields(
            app_entry,
            table,
            "ai.apps",
            text,
            {
                "name": lambda v: _expect_str(v, "ai.apps", "name", text),
                "target": lambda v: _expect_str(v, "ai.apps", "target", text),
            },
        )
        apps.append(app_entry)
    return apps


def _parse_status_order(val: Any, text: str) -> list[StatusItem]:
    raw_items = _expect_str_list(val, "taskbar", "status_order", text)
    parsed: list[StatusItem] = []
    for item in raw_items:
        try:
            parsed.append(StatusItem(item))
        except ValueError:
            valid = ", ".join(repr(member.value) for member in StatusItem)
            raise ConfigError(
                f"invalid status_order item {item!r}; expected one of {valid}",
                line=_find_key_line(text, "taskbar", "status_order"),
            ) from None
    return parsed


def _parse_panels(val: Any, text: str) -> list[str]:
    items = _expect_str_list(val, "", "panels", text)
    for item in items:
        if item not in _VALID_PANEL_IDS:
            valid = ", ".join(repr(p) for p in _PANEL_ORDER)
            raise ConfigError(
                f"unknown panel {item!r}; expected one of {valid}",
                line=_find_key_line(text, "", "panels"),
            )
    return items


_TOP_LEVEL_KEYS: set[str] = {
    "general",
    "island",
    "theme",
    "themes",
    "panels",
    "panels_version",
    "popups",
    "music",
    "calendar",
    "clipboard",
    "notifications",
    "taskmgr",
    "screentime",
    "taskbar",
    "widgets",
    "wallpapers",
    "search",
    "preview",
    "screenshots",
    "ai",
}


def parse(text: str) -> Config:
    """Parse TOML configuration text into a validated ``Config`` object."""
    if tomllib is None:
        raise ConfigError(
            "TOML parser unavailable: use Python 3.11+ or install python3-tomli"
        )

    cleaned = text.lstrip("\ufeff")
    try:
        raw = tomllib.loads(cleaned)
    except tomllib.TOMLDecodeError as exc:
        line = getattr(exc, "lineno", None)
        raise ConfigError(str(exc), line=line) from exc

    _reject_unknown_keys(raw, _TOP_LEVEL_KEYS, "", cleaned)

    cfg = Config(themes={})

    if "theme" in raw:
        cfg.theme = _expect_str(raw["theme"], "", "theme", cleaned)
    if "panels" in raw:
        cfg.panels = _parse_panels(raw["panels"], cleaned)
    if "panels_version" in raw:
        cfg.panels_version = _expect_int(
            raw["panels_version"], "", "panels_version", cleaned, min_value=0
        )

    if "general" in raw:
        sec = _expect_table(raw["general"], "general", "", "general", cleaned)
        _apply_fields(
            cfg.general,
            sec,
            "general",
            cleaned,
            {
                "start_at_login": lambda v: _expect_bool(v, "general", "start_at_login", cleaned),
                "check_updates": lambda v: _expect_bool(v, "general", "check_updates", cleaned),
                "show_tray_icon": lambda v: _expect_bool(v, "general", "show_tray_icon", cleaned),
                "follow": lambda v: _expect_enum(v, FollowMode, "general", "follow", cleaned),
                "fixed_monitor": lambda v: (
                    _expect_str(v, "general", "fixed_monitor", cleaned) or None
                ),
                "language": lambda v: _expect_str(v, "general", "language", cleaned),
                "system_accent": lambda v: _expect_bool(v, "general", "system_accent", cleaned),
                "alt_tab": lambda v: _expect_enum(v, Opens, "general", "alt_tab", cleaned),
            },
        )

    if "island" in raw:
        sec = _expect_table(raw["island"], "island", "", "island", cleaned)
        _apply_fields(
            cfg.island,
            sec,
            "island",
            cleaned,
            {
                "shape": lambda v: _expect_enum(v, Shape, "island", "shape", cleaned),
                "collapsed_w": lambda v: _expect_float(v, "island", "collapsed_w", cleaned),
                "collapsed_h": lambda v: _expect_float(v, "island", "collapsed_h", cleaned),
                "expanded_w": lambda v: _expect_float(v, "island", "expanded_w", cleaned),
                "expanded_h": lambda v: _expect_float(v, "island", "expanded_h", cleaned),
                "radius_collapsed": lambda v: _expect_float(v, "island", "radius_collapsed", cleaned),
                "radius_expanded": lambda v: _expect_float(v, "island", "radius_expanded", cleaned),
                "top_offset": lambda v: _expect_float(v, "island", "top_offset", cleaned),
                "collapse_delay_ms": lambda v: _expect_int(
                    v, "island", "collapse_delay_ms", cleaned, min_value=0
                ),
                "open_on": lambda v: _expect_enum(v, OpenOn, "island", "open_on", cleaned),
                "key": lambda v: normalize_hotkey(
                    _expect_str(v, "island", "key", cleaned),
                    line=_find_key_line(cleaned, "island", "key"),
                ),
                "hover_delay_ms": lambda v: _expect_int(
                    v, "island", "hover_delay_ms", cleaned, min_value=0
                ),
                "hide_in_fullscreen": lambda v: _expect_bool(v, "island", "hide_in_fullscreen", cleaned),
                "fullscreen_clock": lambda v: _expect_bool(v, "island", "fullscreen_clock", cleaned),
                "dodge": lambda v: _expect_enum(v, Dodge, "island", "dodge", cleaned),
                "idle": lambda v: _expect_enum(v, Idle, "island", "idle", cleaned),
                "clock_date": lambda v: _expect_enum(v, ClockDate, "island", "clock_date", cleaned),
                "slim_w": lambda v: _expect_float(v, "island", "slim_w", cleaned),
                "slim_h": lambda v: _expect_float(v, "island", "slim_h", cleaned),
                "solid": lambda v: _expect_bool(v, "island", "solid", cleaned),
                "opacity": lambda v: _expect_float(v, "island", "opacity", cleaned),
                "music_line": lambda v: _expect_bool(v, "island", "music_line", cleaned),
                "music_title": lambda v: _expect_bool(v, "island", "music_title", cleaned),
                "reserve": lambda v: _expect_bool(v, "island", "reserve", cleaned),
                "clock_size": lambda v: _expect_float(v, "island", "clock_size", cleaned),
            },
        )

    explicit_accent_themes: set[str] = set()
    if "themes" in raw:
        themes_tbl = _expect_table(raw["themes"], "themes", "", "themes", cleaned)
        for theme_name, theme_val in themes_tbl.items():
            sub_sec = f"themes.{theme_name}"
            sub_tbl = _expect_table(theme_val, sub_sec, "themes", theme_name, cleaned)
            if "accent" in sub_tbl:
                explicit_accent_themes.add(theme_name)
            cfg.themes[theme_name] = _parse_theme_table(sub_tbl, sub_sec, cleaned)

    if "popups" in raw:
        sec = _expect_table(raw["popups"], "popups", "", "popups", cleaned)
        _apply_fields(
            cfg.popups,
            sec,
            "popups",
            cleaned,
            {
                "volume": lambda v: _expect_bool(v, "popups", "volume", cleaned),
                "mic": lambda v: _expect_bool(v, "popups", "mic", cleaned),
                "caps_lock": lambda v: _expect_bool(v, "popups", "caps_lock", cleaned),
                "brightness": lambda v: _expect_bool(v, "popups", "brightness", cleaned),
                "bluetooth": lambda v: _expect_bool(v, "popups", "bluetooth", cleaned),
                "bluetooth_gone": lambda v: _expect_bool(v, "popups", "bluetooth_gone", cleaned),
                "notifications": lambda v: _expect_bool(v, "popups", "notifications", cleaned),
                "wifi": lambda v: _expect_bool(v, "popups", "wifi", cleaned),
                "duration_ms": lambda v: _expect_int(
                    v, "popups", "duration_ms", cleaned, min_value=100
                ),
            },
        )

    if "music" in raw:
        sec = _expect_table(raw["music"], "music", "", "music", cleaned)
        _apply_fields(
            cfg.music,
            sec,
            "music",
            cleaned,
            {
                "lyrics": lambda v: _expect_bool(v, "music", "lyrics", cleaned),
                "closed_lyrics": lambda v: _expect_bool(v, "music", "closed_lyrics", cleaned),
                "pin_closed_lyrics": lambda v: _expect_bool(v, "music", "pin_closed_lyrics", cleaned),
                "tint": lambda v: _expect_bool(v, "music", "tint", cleaned),
                "player": lambda v: _expect_str(v, "music", "player", cleaned),
                "icons_only": lambda v: _expect_bool(v, "music", "icons_only", cleaned),
                "clock": lambda v: _expect_bool(v, "music", "clock", cleaned),
            },
        )

    if "calendar" in raw:
        sec = _expect_table(raw["calendar"], "calendar", "", "calendar", cleaned)
        _apply_fields(
            cfg.calendar,
            sec,
            "calendar",
            cleaned,
            {"notes": lambda v: _expect_bool(v, "calendar", "notes", cleaned)},
        )

    if "clipboard" in raw:
        sec = _expect_table(raw["clipboard"], "clipboard", "", "clipboard", cleaned)
        _apply_fields(
            cfg.clipboard,
            sec,
            "clipboard",
            cleaned,
            {
                "enabled": lambda v: _expect_bool(v, "clipboard", "enabled", cleaned),
                "max_items": lambda v: _expect_int(
                    v, "clipboard", "max_items", cleaned, min_value=1
                ),
                "capture_private": lambda v: _expect_bool(v, "clipboard", "capture_private", cleaned),
                "paste_on_click": lambda v: _expect_bool(v, "clipboard", "paste_on_click", cleaned),
                "skip_apps": lambda v: _expect_str_list(v, "clipboard", "skip_apps", cleaned),
            },
        )

    if "notifications" in raw:
        sec = _expect_table(raw["notifications"], "notifications", "", "notifications", cleaned)
        _apply_fields(
            cfg.notifications,
            sec,
            "notifications",
            cleaned,
            {
                "enabled": lambda v: _expect_bool(v, "notifications", "enabled", cleaned),
                "muted_apps": lambda v: _expect_str_list(v, "notifications", "muted_apps", cleaned),
                "without_banners": lambda v: _expect_bool(v, "notifications", "without_banners", cleaned),
            },
        )

    if "taskmgr" in raw:
        sec = _expect_table(raw["taskmgr"], "taskmgr", "", "taskmgr", cleaned)
        _apply_fields(
            cfg.taskmgr,
            sec,
            "taskmgr",
            cleaned,
            {
                "rows": lambda v: _expect_int(v, "taskmgr", "rows", cleaned, min_value=1),
                "sort": lambda v: _expect_enum(v, SortBy, "taskmgr", "sort", cleaned),
            },
        )

    if "screentime" in raw:
        sec = _expect_table(raw["screentime"], "screentime", "", "screentime", cleaned)
        _apply_fields(
            cfg.screentime,
            sec,
            "screentime",
            cleaned,
            {"keep": lambda v: _expect_enum(v, KeepTime, "screentime", "keep", cleaned)},
        )

    if "taskbar" in raw:
        sec = _expect_table(raw["taskbar"], "taskbar", "", "taskbar", cleaned)
        _apply_fields(
            cfg.taskbar,
            sec,
            "taskbar",
            cleaned,
            {
                "enabled": lambda v: _expect_bool(v, "taskbar", "enabled", cleaned),
                "preview": lambda v: _expect_bool(v, "taskbar", "preview", cleaned),
                "monitors": lambda v: _expect_enum(v, BarMonitors, "taskbar", "monitors", cleaned),
                "shape": lambda v: _expect_enum(v, BarShape, "taskbar", "shape", cleaned),
                "edge": lambda v: _expect_enum(v, BarEdge, "taskbar", "edge", cleaned),
                "autohide": lambda v: _expect_bool(v, "taskbar", "autohide", cleaned),
                "under": lambda v: _expect_bool(v, "taskbar", "under", cleaned),
                "hide": lambda v: _expect_enum(v, BarHide, "taskbar", "hide", cleaned),
                "show_on_notification": lambda v: _expect_bool(v, "taskbar", "show_on_notification", cleaned),
                "apps": lambda v: _expect_enum(v, BarApps, "taskbar", "apps", cleaned),
                "tray": lambda v: _expect_enum(v, BarMonitors, "taskbar", "tray", cleaned),
                "compact_status_icons": lambda v: _expect_bool(v, "taskbar", "compact_status_icons", cleaned),
                "badges": lambda v: _expect_bool(v, "taskbar", "badges", cleaned),
                "zoom": lambda v: _expect_bool(v, "taskbar", "zoom", cleaned),
                "highlight": lambda v: _expect_bool(v, "taskbar", "highlight", cleaned),
                "speed": lambda v: _expect_enum(v, BarSpeed, "taskbar", "speed", cleaned),
                "vertical_align": lambda v: _expect_enum(v, VerticalAlign, "taskbar", "vertical_align", cleaned),
                "trash": lambda v: _expect_bool(v, "taskbar", "trash", cleaned),
                "desktop": lambda v: _expect_bool(v, "taskbar", "desktop", cleaned),
                "desktop_line": lambda v: _expect_bool(v, "taskbar", "desktop_line", cleaned),
                "search": lambda v: _expect_bool(v, "taskbar", "search", cleaned),
                "mic": lambda v: _expect_bool(v, "taskbar", "mic", cleaned),
                "network": lambda v: _expect_bool(v, "taskbar", "network", cleaned),
                "net_speed": lambda v: _expect_bool(v, "taskbar", "net_speed", cleaned),
                "sound": lambda v: _expect_bool(v, "taskbar", "sound", cleaned),
                "show_battery": lambda v: _expect_bool(v, "taskbar", "show_battery", cleaned),
                "quick": lambda v: _expect_enum(v, QuickButton, "taskbar", "quick", cleaned),
                "battery": lambda v: _expect_enum(v, BatteryOpens, "taskbar", "battery", cleaned),
                "language": lambda v: _expect_bool(v, "taskbar", "language", cleaned),
                "ime": lambda v: _expect_bool(v, "taskbar", "ime", cleaned),
                "start_logo": lambda v: _expect_enum(v, StartLogo, "taskbar", "start_logo", cleaned),
                "start": lambda v: _expect_bool(v, "taskbar", "start", cleaned),
                "start_opens": lambda v: _expect_enum(v, Opens, "taskbar", "start_opens", cleaned),
                "search_opens": lambda v: _expect_enum(v, Opens, "taskbar", "search_opens", cleaned),
                "super_keys": lambda v: _expect_bool(v, "taskbar", "super_keys", cleaned),
                "start_pinned": lambda v: _expect_str_list(v, "taskbar", "start_pinned", cleaned),
                "width": lambda v: _expect_enum(v, BarWidth, "taskbar", "width", cleaned),
                "clock": lambda v: _expect_bool(v, "taskbar", "clock", cleaned),
                "wheel_volume": lambda v: _expect_bool(v, "taskbar", "wheel_volume", cleaned),
                "middle_close": lambda v: _expect_bool(v, "taskbar", "middle_close", cleaned),
                "height": lambda v: _expect_float(v, "taskbar", "height", cleaned),
                "gap": lambda v: _expect_float(v, "taskbar", "gap", cleaned),
                "icons": lambda v: _expect_float(v, "taskbar", "icons", cleaned),
                "pinned": lambda v: _expect_str_list(v, "taskbar", "pinned", cleaned),
                "system_pins": lambda v: _expect_str_list(v, "taskbar", "system_pins", cleaned),
                "tray_order": lambda v: _expect_str_list(v, "taskbar", "tray_order", cleaned),
                "tray_shown": lambda v: _expect_str_list(v, "taskbar", "tray_shown", cleaned),
                "tray_hidden": lambda v: _expect_str_list(v, "taskbar", "tray_hidden", cleaned),
                "status_order": lambda v: _parse_status_order(v, cleaned),
            },
        )

    if "widgets" in raw:
        sec = _expect_table(raw["widgets"], "widgets", "", "widgets", cleaned)
        _apply_fields(
            cfg.widgets,
            sec,
            "widgets",
            cleaned,
            {
                "place": lambda v: _expect_str(v, "widgets", "place", cleaned),
                "units": lambda v: _expect_enum(v, TempUnit, "widgets", "units", cleaned),
            },
        )

    if "wallpapers" in raw:
        sec = _expect_table(raw["wallpapers"], "wallpapers", "", "wallpapers", cleaned)
        _apply_fields(
            cfg.wallpapers,
            sec,
            "wallpapers",
            cleaned,
            {
                "daily": lambda v: _expect_bool(v, "wallpapers", "daily", cleaned),
                "from": lambda v: _expect_str(v, "wallpapers", "from", cleaned),
            },
            renames={"from": "section"},
        )

    if "search" in raw:
        sec = _expect_table(raw["search"], "search", "", "search", cleaned)
        _apply_fields(
            cfg.search,
            sec,
            "search",
            cleaned,
            {
                "key": lambda v: normalize_hotkey(
                    _expect_str(v, "search", "key", cleaned),
                    line=_find_key_line(cleaned, "search", "key"),
                ),
                "new_window": lambda v: _expect_str_list(v, "search", "new_window", cleaned),
            },
        )

    if "preview" in raw:
        sec = _expect_table(raw["preview"], "preview", "", "preview", cleaned)
        _apply_fields(
            cfg.preview,
            sec,
            "preview",
            cleaned,
            {"enabled": lambda v: _expect_bool(v, "preview", "enabled", cleaned)},
        )

    if "screenshots" in raw:
        sec = _expect_table(raw["screenshots"], "screenshots", "", "screenshots", cleaned)
        _apply_fields(
            cfg.screenshots,
            sec,
            "screenshots",
            cleaned,
            {
                "key": lambda v: normalize_hotkey(
                    _expect_str(v, "screenshots", "key", cleaned),
                    line=_find_key_line(cleaned, "screenshots", "key"),
                ),
                "copy": lambda v: _expect_bool(v, "screenshots", "copy", cleaned),
            },
        )

    if "ai" in raw:
        sec = _expect_table(raw["ai"], "ai", "", "ai", cleaned)
        _apply_fields(
            cfg.ai,
            sec,
            "ai",
            cleaned,
            {
                "hidden": lambda v: _expect_str_list(v, "ai", "hidden", cleaned),
                "order": lambda v: _expect_str_list(v, "ai", "order", cleaned),
                "apps": lambda v: _parse_ai_apps(v, cleaned),
            },
        )

    cfg.ensure_builtin_themes()

    if cfg.general.system_accent:
        sys_accent = _get_system_accent()
        if sys_accent is not None:
            for name, theme in list(cfg.themes.items()):
                if name not in explicit_accent_themes:
                    cfg.themes[name] = theme.with_accent(sys_accent)

    if cfg.island.opacity is not None:
        cfg.themes = {
            name: theme.with_opacity(cfg.island.opacity)
            for name, theme in cfg.themes.items()
        }

    cfg.add_later_panels()
    return cfg


class ConfigHolder:
    """Thread-safe holder for the live config; failed reloads keep the last good one."""

    def __init__(self, initial: Optional[Config] = None) -> None:
        self._lock = threading.RLock()
        self._current: Config = initial if initial is not None else Config()
        self.last_error: Optional[ConfigError] = None

    @property
    def current(self) -> Config:
        with self._lock:
            return self._current

    def reload(self, text: str) -> Config:
        """Parse ``text`` and swap in the new config; raise ``ConfigError`` on failure."""
        parsed = parse(text)
        with self._lock:
            self._current = parsed
            self.last_error = None
            return parsed

    def load_file(self, path: Optional[Path] = None) -> tuple[Config, Optional[ConfigError]]:
        """Read and apply ``config.toml``; keep the last valid config if reading fails."""
        target = path if path is not None else CONFIG_FILE
        if not target.exists():
            with self._lock:
                self._current = Config()
                self.last_error = None
                return self._current, None
        try:
            text = target.read_text(encoding="utf-8")
            return self.reload(text), None
        except OSError as exc:
            err = ConfigError(f"could not read {target}: {exc}")
            with self._lock:
                self.last_error = err
                return self._current, err
        except ConfigError as exc:
            with self._lock:
                self.last_error = exc
                return self._current, exc
