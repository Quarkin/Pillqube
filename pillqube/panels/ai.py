"""AI panel: quick-launch assistant tiles with spring-animated drag-to-reorder."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import re
import time
from typing import Any, Optional
import urllib.parse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

import cairo

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import AiCfg, Rgba, Theme
from pillqube.core.constants import CONFIG_DIR, CONFIG_FILE, PanelId
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

# Grid & visual constants (logical pixels)
COLUMNS = 7
GAP = 6.0
RADIUS = 16.0
TILE_ALPHA = 0x12
LOGO_PX = 30.0
LABEL_H = 16.0
SPACE = 10.0

# Drag & critically damped spring physics (1/s)
DRAG_START_PX = 6.0
SLOT_INSET = 2.0
OVERFLOW_PX = 6.0
LIFT_GROW = 2.5

OMEGA_SLOT = 22.0
OMEGA_FOLLOW = 55.0
OMEGA_DROP = 24.0
OMEGA_LIFT = 26.0
MAX_DT = 0.05
REST_POS = 0.15
REST_VEL = 3.0
REST_LIFT = 0.005
REST_LIFT_VEL = 0.05
FRAME_MS = 16

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)


# --- Built-in assistant links (all strictly HTTPS; customize via [ai] in config.toml) ---


@dataclass(frozen=True)
class _LinkDef:
    key: str
    name: str
    url: str
    badge_bg: tuple[float, float, float]
    monogram: str


_BUILTIN_LINKS: tuple[_LinkDef, ...] = (
    _LinkDef("chatgpt", "ChatGPT", "https://chatgpt.com", (0.06, 0.64, 0.50), "G"),
    _LinkDef("claude", "Claude", "https://claude.ai", (0.85, 0.47, 0.34), "C"),
    _LinkDef("gemini", "Gemini", "https://gemini.google.com", (0.26, 0.52, 0.96), "✦"),
    _LinkDef("perplexity", "Perplexity", "https://www.perplexity.ai", (0.13, 0.59, 0.63), "P"),
    _LinkDef("copilot", "Copilot", "https://copilot.microsoft.com", (0.19, 0.48, 0.92), "Co"),
    _LinkDef("deepseek", "DeepSeek", "https://chat.deepseek.com", (0.30, 0.42, 0.95), "D"),
    _LinkDef("grok", "Grok", "https://grok.com", (0.16, 0.16, 0.18), "X"),
    _LinkDef("mistral", "Le Chat", "https://chat.mistral.ai", (0.96, 0.45, 0.15), "M"),
    _LinkDef("poe", "Poe", "https://poe.com", (0.45, 0.30, 0.85), "Po"),
    _LinkDef("notebooklm", "NotebookLM", "https://notebooklm.google.com", (0.18, 0.65, 0.45), "N"),
    _LinkDef("huggingchat", "HuggingChat", "https://huggingface.co/chat", (0.95, 0.72, 0.12), "H"),
    _LinkDef("meta", "Meta AI", "https://www.meta.ai", (0.08, 0.49, 0.95), "∞"),
    _LinkDef("qwen", "Qwen", "https://chat.qwen.ai", (0.38, 0.35, 0.90), "Q"),
    _LinkDef("you", "You.com", "https://you.com", (0.24, 0.36, 0.82), "Y"),
)
_BRAND_MAP: dict[str, _LinkDef] = {item.key: item for item in _BUILTIN_LINKS}


# --- Domain types & pure helpers ---


@dataclass(frozen=True)
class Tile:
    key: str
    name: str
    target: str
    face_kind: str  # "brand", "site", "app"
    brand_key: str = ""


@dataclass
class _RectF:
    x: float
    y: float
    w: float
    h: float

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h

    def inset(self, amount: float) -> _RectF:
        return _RectF(
            self.x + amount,
            self.y + amount,
            max(0.0, self.w - 2.0 * amount),
            max(0.0, self.h - 2.0 * amount),
        )


@dataclass
class _Spring:
    pos: float = 0.0
    vel: float = 0.0

    def snap(self, target: float) -> None:
        self.pos = target
        self.vel = 0.0

    def step(
        self,
        target: float,
        omega: float,
        dt: float,
        rest_dist: float,
        rest_vel: float,
    ) -> bool:
        clamped_dt = max(0.0, min(MAX_DT, dt))
        decay = math.exp(-omega * clamped_dt)
        diff = self.pos - target
        carry = (self.vel + omega * diff) * clamped_dt
        self.pos = target + (diff + carry) * decay
        self.vel = (self.vel - omega * carry) * decay
        moving = abs(self.pos - target) > rest_dist or abs(self.vel) > rest_vel
        if not moving:
            self.snap(target)
        return moving


@dataclass
class _Motion:
    x: _Spring
    y: _Spring
    lift: _Spring

    @classmethod
    def at(cls, x: float, y: float) -> _Motion:
        return cls(_Spring(x, 0.0), _Spring(y, 0.0), _Spring(0.0, 0.0))


@dataclass
class _Drag:
    key: str
    index: int
    before: list[str]
    origin: tuple[float, float]
    grab: tuple[float, float]
    pointer: tuple[float, float]
    active: bool = False


def is_site(target: str) -> bool:
    """Allow only clean ``https://`` URLs with a non-empty hostname."""
    cleaned = target.strip()
    if (
        not cleaned
        or any(ch.isspace() for ch in cleaned)
        or "\x00" in cleaned
        or "\r" in cleaned
        or "\n" in cleaned
    ):
        return False
    parsed = urllib.parse.urlparse(cleaned)
    return parsed.scheme == "https" and bool(parsed.hostname)


def _safe_app_target(target: str) -> bool:
    cleaned = target.strip()
    low = cleaned.lower()
    if (
        not cleaned
        or "\x00" in cleaned
        or "\r" in cleaned
        or "\n" in cleaned
        or cleaned.startswith("-")
    ):
        return False
    if "://" in low:
        return False
    return not low.startswith(("javascript:", "data:", "vbscript:", "file:", "http:"))


def build_tiles(ai_cfg: AiCfg) -> list[Tile]:
    """Assemble visible assistant tiles honoring ``hidden``, ``apps``, and ``order``."""
    hidden = {entry.strip().lower() for entry in ai_cfg.hidden if entry.strip()}
    assembled: list[Tile] = []
    seen_keys: set[str] = set()

    for link in _BUILTIN_LINKS:
        if link.key.lower() in hidden or link.name.lower() in hidden:
            continue
        assembled.append(
            Tile(
                key=link.key,
                name=link.name,
                target=link.url,
                face_kind="brand",
                brand_key=link.key,
            )
        )
        seen_keys.add(link.key.lower())

    for custom in ai_cfg.apps:
        name = custom.name.strip()
        target = custom.target.strip()
        if not name or not target:
            continue
        key = target.lower() if not is_site(target) else target
        if (
            key.lower() in hidden
            or name.lower() in hidden
            or target.lower() in hidden
            or key.lower() in seen_keys
        ):
            continue
        if is_site(target):
            face_kind = "site"
        elif _safe_app_target(target):
            face_kind = "app"
        else:
            continue
        assembled.append(Tile(key=key, name=name, target=target, face_kind=face_kind))
        seen_keys.add(key.lower())

    if ai_cfg.order:
        rank = {k.strip().lower(): idx for idx, k in enumerate(ai_cfg.order) if k.strip()}
        assembled.sort(
            key=lambda item: (0, rank[item.key.lower()])
            if item.key.lower() in rank
            else (1, 0)
        )
    return assembled


def reordered(existing: list[str], shown: list[str]) -> list[str]:
    """Apply ``shown``'s new order while keeping hidden entries in place."""
    dedup_existing: list[str] = []
    seen_ex: set[str] = set()
    for key in existing:
        low = key.lower()
        if low not in seen_ex:
            seen_ex.add(low)
            dedup_existing.append(key)

    shown_low = {key.lower() for key in shown}
    it = iter(shown)
    result: list[str] = []
    for key in dedup_existing:
        if key.lower() in shown_low:
            nxt = next(it, None)
            if nxt is not None:
                result.append(nxt)
        else:
            result.append(key)
    result.extend(it)
    return result


def tile_rect(index: int, count: int, area: _RectF) -> _RectF:
    cols = max(1, min(max(1, count), COLUMNS))
    rows = max(1, math.ceil(max(1, count) / float(cols)))
    w = max(1.0, (area.w - GAP * (cols - 1)) / float(cols))
    h = max(1.0, (area.h - GAP * (rows - 1)) / float(rows))
    col = index % cols
    row = index // cols
    return _RectF(
        x=area.x + col * (w + GAP),
        y=area.y + row * (h + GAP),
        w=w,
        h=h,
    )


def drag_top_left(
    pointer: tuple[float, float],
    grab: tuple[float, float],
    size: tuple[float, float],
    area: _RectF,
) -> tuple[float, float]:
    min_x = area.x - OVERFLOW_PX
    max_x = max(min_x, area.x + area.w - size[0] + OVERFLOW_PX)
    min_y = area.y - OVERFLOW_PX
    max_y = max(min_y, area.y + area.h - size[1] + OVERFLOW_PX)
    return (
        max(min_x, min(max_x, pointer[0] - grab[0])),
        max(min_y, min(max_y, pointer[1] - grab[1])),
    )


def target_slot(
    cx: float,
    cy: float,
    current: int,
    count: int,
    area: _RectF,
) -> int:
    if count <= 1:
        return 0
    for idx in range(count):
        if tile_rect(idx, count, area).inset(SLOT_INSET).contains(cx, cy):
            return idx
    last = tile_rect(count - 1, count, area)
    if cy >= last.y and cx >= last.x + last.w:
        return count - 1
    if not area.contains(cx, cy):
        best_idx = current
        best_dist = float("inf")
        for idx in range(count):
            rect = tile_rect(idx, count, area)
            dx = (rect.x + rect.w / 2.0) - cx
            dy = (rect.y + rect.h / 2.0) - cy
            dist = dx * dx + dy * dy
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        return best_idx
    return current


def _same_area(a: _RectF, b: _RectF) -> bool:
    return (
        abs(a.x - b.x) < 0.5
        and abs(a.y - b.y) < 0.5
        and abs(a.w - b.w) < 0.5
        and abs(a.h - b.h) < 0.5
    )


def _animations_enabled() -> bool:
    settings = Gtk.Settings.get_default()
    if settings is None:
        return True
    try:
        return bool(settings.get_property("gtk-enable-animations"))
    except Exception:  # noqa: BLE001
        return True


# --- Desktop app lookup & launching ---


def _find_desktop_app(target: str) -> Optional[Gio.AppInfo]:
    cleaned = target.strip()
    if not _safe_app_target(cleaned):
        return None
    if "/" not in cleaned and "\\" not in cleaned:
        for candidate in (cleaned, f"{cleaned}.desktop"):
            try:
                info = Gio.DesktopAppInfo.new(candidate)
                if info is not None:
                    return info
            except (TypeError, GLib.Error):
                pass
    low = cleaned.lower()
    try:
        for info in Gio.AppInfo.get_all():
            app_id = (info.get_id() or "").lower()
            name = (info.get_name() or "").strip().lower()
            if app_id == low or app_id == f"{low}.desktop" or name == low:
                return info
    except Exception:  # noqa: BLE001
        pass
    return None


def _launch_app_target(target: str) -> bool:
    info = _find_desktop_app(target)
    if info is None:
        return False
    try:
        return bool(info.launch([], None))
    except GLib.Error as exc:
        logger.debug("ai app launch failed for %s: %s", target, exc)
        return False


def _load_app_icon(target: str, size_px: int) -> Optional[GdkPixbuf.Pixbuf]:
    info = _find_desktop_app(target)
    if info is None:
        return None
    gicon = info.get_icon()
    if gicon is None:
        return None
    icon_theme = Gtk.IconTheme.get_default()
    if icon_theme is None:
        return None
    try:
        icon_info = icon_theme.lookup_by_gicon(
            gicon,
            size_px,
            Gtk.IconLookupFlags.FORCE_SIZE,
        )
        if icon_info is None:
            return None
        return icon_info.load_icon()
    except GLib.Error:
        return None


# --- Quote-aware comment-preserving TOML saver for [ai] order ---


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


def _bracket_delta(raw_line: str) -> int:
    quote: Optional[str] = None
    delta = 0
    i = 0
    n = len(raw_line)
    while i < n:
        ch = raw_line[i]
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
        if ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            delta += 1
        elif ch == "]":
            delta -= 1
        i += 1
    return delta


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
        return "[" + ", ".join(_format_toml_scalar(item) for item in value) + "]"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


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


def _save_ai_order(order: list[str]) -> bool:
    """Persist ``[ai] order = [...]`` atomically while keeping existing comments."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config for ai.order: %s", exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    array_toml = "[" + ", ".join(json.dumps(k, ensure_ascii=False) for k in order) + "]"
    lines = body.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(r"^\s*order\s*=")

    out: list[str] = []
    in_multiline: Optional[str] = None
    current_section = ""
    found_section = False
    replaced = False
    skip_brackets = 0

    for raw_line in lines:
        if skip_brackets > 0:
            skip_brackets += _bracket_delta(raw_line)
            if skip_brackets < 0:
                skip_brackets = 0
            continue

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
            if current_section == "ai" and not replaced:
                out.append(f"order = {array_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "ai":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "ai" and not replaced and key_re.match(line):
            _, rhs = line.split("=", 1)
            code, comment = _split_comment(rhs)
            depth = _bracket_delta(code)
            if depth > 0:
                skip_brackets = depth
                out.append(f"order = {array_toml}{ending}")
            else:
                suffix = f" {comment}" if comment else ""
                out.append(f"order = {array_toml}{suffix}{ending}")
            replaced = True
            continue

        in_multiline = _scan_multiline_state(line, in_multiline)
        out.append(raw_line)

    if current_section == "ai" and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"order = {array_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[ai]{newline}order = {array_toml}{newline}")

    candidate = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        parsed = config_mod.parse(candidate)
        if parsed.ai.order != order:
            raise config_mod.ConfigError("ai.order mismatch after update")
        final_text = candidate
    except config_mod.ConfigError:
        if config_mod.tomllib is None:
            return False
        try:
            raw_tbl = config_mod.tomllib.loads(body)
        except Exception:  # noqa: BLE001
            return False
        ai_tbl = raw_tbl.setdefault("ai", {})
        if not isinstance(ai_tbl, dict):
            raw_tbl["ai"] = {}
            ai_tbl = raw_tbl["ai"]
        ai_tbl["order"] = list(order)
        try:
            final_text = _dump_toml(raw_tbl)
            config_mod.parse(final_text)
        except (ValueError, config_mod.ConfigError):
            return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, final_text.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not save ai.order: %s", exc)
        return False


# --- Cairo drawing helpers ---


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


def _set_rgba(
    cr: cairo.Context,
    colour: Rgba,
    alpha_override: Optional[float] = None,
) -> None:
    alpha = (colour.a / 255.0) if alpha_override is None else alpha_override
    cr.set_source_rgba(colour.r / 255.0, colour.g / 255.0, colour.b / 255.0, alpha)


def _ellipsize(cr: cairo.Context, text: str, max_w: float) -> str:
    if max_w <= 6.0:
        return ""
    if cr.text_extents(text).x_advance <= max_w:
        return text
    ellipsis = "…"
    trimmed = text
    while trimmed and cr.text_extents(trimmed + ellipsis).x_advance > max_w:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


# --- AI Panel ---


class AiPanel(BasePanel):
    """GTK 3 AI assistants panel with Cairo brand badges and spring drag-to-reorder."""

    panel_id = PanelId.AI

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._tiles: list[Tile] = self._load_tiles()
        self._area: Optional[_RectF] = None
        self._drag: Optional[_Drag] = None
        self._floating: Optional[str] = None
        self._hover_idx: Optional[int] = None
        self._touch_idx: Optional[int] = None
        self._cursor_mode: str = "default"

        self._motion: dict[str, _Motion] = {}
        self._last_step: Optional[float] = None
        self._anim_timer: Optional[int] = None
        self._app_icons: dict[str, Optional[GdkPixbuf.Pixbuf]] = {}
        self._stopped = False

    def _theme(self) -> Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else Theme()

    def _load_tiles(self) -> list[Tile]:
        cfg = getattr(self.app, "config", None)
        ai_cfg = cfg.ai if cfg is not None else config_mod.AiCfg()
        return build_tiles(ai_cfg)

    def _set_cursor(self, mode: str) -> None:
        if mode == self._cursor_mode or self._widget is None:
            return
        self._cursor_mode = mode
        gdk_win = self._canvas.get_window()
        if gdk_win is None:
            return
        if mode == "default":
            gdk_win.set_cursor(None)
            return
        display = gdk_win.get_display()
        if display is None:
            return
        cursor = Gdk.Cursor.new_from_name(display, mode)
        gdk_win.set_cursor(cursor)

    # --- UI construction ---

    def build(self) -> Gtk.Widget:
        self._canvas = Gtk.DrawingArea()
        self._canvas.set_hexpand(True)
        self._canvas.set_vexpand(True)
        self._canvas.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self._canvas.connect("draw", self._on_draw)
        self._canvas.connect("button-press-event", self._on_button_press)
        self._canvas.connect("motion-notify-event", self._on_motion)
        self._canvas.connect("button-release-event", self._on_button_release)
        self._canvas.connect("leave-notify-event", self._on_leave)
        self._canvas.connect("grab-broken-event", self._on_grab_broken)
        return self._canvas

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._tiles = self._load_tiles()
        self._drag = None
        self._touch_idx = None
        self._hover_idx = None
        self._set_cursor("default")
        self._reset_motion()
        if self._widget is not None:
            self._canvas.queue_draw()

    def on_close(self) -> None:
        super().on_close()
        self._cancel_drag()
        self._touch_idx = None
        self._hover_idx = None
        self._set_cursor("default")
        self._reset_motion()
        self._app_icons.clear()

    def on_rest(self) -> None:
        if not self._is_open:
            self._app_icons.clear()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            if self._drag is None or not self._drag.active:
                new_tiles = self._load_tiles()
                same_keys = [t.key for t in new_tiles] == [t.key for t in self._tiles]
                self._tiles = new_tiles
                # Preserve in-flight drop animation when reload reflects our own reorder.
                if not same_keys:
                    self._reset_motion()
            if self._is_open and self._widget is not None:
                self._canvas.queue_draw()

    def holds_open(self) -> bool:
        return self._drag is not None and self._drag.active

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_drag()
        self._set_cursor("default")
        self._reset_motion()
        self._app_icons.clear()
        super().shutdown()

    # --- Spring motion helpers ---

    def _reset_motion(self) -> None:
        self._floating = None
        self._motion.clear()
        self._last_step = None
        self._stop_anim_timer()

    def _ensure_anim_timer(self) -> None:
        if self._stopped or self._anim_timer is not None:
            return
        self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _stop_anim_timer(self) -> None:
        if self._anim_timer is not None:
            GLib.source_remove(self._anim_timer)
            self._anim_timer = None

    def _on_anim_tick(self) -> bool:
        if self._stopped or not self._is_open or self._widget is None:
            self._anim_timer = None
            return False
        self._canvas.queue_draw()
        if not self._motion and not (self._drag is not None and self._drag.active):
            self._anim_timer = None
            return False
        return True

    def _restore_order(self, before: list[str]) -> None:
        rank = {k: i for i, k in enumerate(before)}
        self._tiles.sort(key=lambda item: rank.get(item.key, len(before)))

    def _cancel_drag(self) -> None:
        drag = self._drag
        self._drag = None
        if drag is not None and drag.active:
            self._restore_order(drag.before)

    def _update_drag_order(self, area: _RectF) -> None:
        drag = self._drag
        if drag is None or not drag.active:
            return
        count = len(self._tiles)
        if count <= 1:
            return
        sample = tile_rect(0, count, area)
        tx, ty = drag_top_left(drag.pointer, drag.grab, (sample.w, sample.h), area)
        nxt = target_slot(
            tx + sample.w / 2.0,
            ty + sample.h / 2.0,
            drag.index,
            count,
            area,
        )
        if nxt != drag.index and 0 <= drag.index < count and 0 <= nxt < count:
            moved = self._tiles.pop(drag.index)
            self._tiles.insert(nxt, moved)
            drag.index = nxt

    def _step_motion(self, area: _RectF, dt: float, animate: bool) -> bool:
        count = len(self._tiles)
        dragging_key = (
            self._drag.key
            if (self._drag is not None and self._drag.active)
            else None
        )
        if count == 0 or (dragging_key is None and not self._motion):
            self._floating = None
            self._motion.clear()
            return False

        sample = tile_rect(0, count, area)
        drag_target = (
            drag_top_left(self._drag.pointer, self._drag.grab, (sample.w, sample.h), area)
            if (self._drag is not None and self._drag.active)
            else None
        )
        any_moving = dragging_key is not None

        for idx, item in enumerate(self._tiles):
            slot = tile_rect(idx, count, area)
            if dragging_key == item.key and drag_target is not None:
                tx, ty = drag_target
                t_lift, omega = 1.0, OMEGA_FOLLOW
            elif self._floating == item.key:
                tx, ty = slot.x, slot.y
                t_lift, omega = 0.0, OMEGA_DROP
            else:
                tx, ty = slot.x, slot.y
                t_lift, omega = 0.0, OMEGA_SLOT

            state = self._motion.get(item.key)
            if state is None:
                state = _Motion.at(slot.x, slot.y)
                self._motion[item.key] = state

            if not animate:
                state.x.snap(tx)
                state.y.snap(ty)
                state.lift.snap(t_lift)
            else:
                any_moving = state.x.step(tx, omega, dt, REST_POS, REST_VEL) or any_moving
                any_moving = state.y.step(ty, omega, dt, REST_POS, REST_VEL) or any_moving
                any_moving = (
                    state.lift.step(t_lift, OMEGA_LIFT, dt, REST_LIFT, REST_LIFT_VEL)
                    or any_moving
                )

        valid_keys = {item.key for item in self._tiles}
        self._motion = {k: v for k, v in self._motion.items() if k in valid_keys}

        if not any_moving:
            self._floating = None
            self._motion.clear()
            self._last_step = None
            return False
        return animate

    # --- Launching ---

    def _open_tile(self, index: int) -> None:
        if not (0 <= index < len(self._tiles)):
            return
        item = self._tiles[index]
        if is_site(item.target):
            try:
                Gio.AppInfo.launch_default_for_uri(item.target, None)
            except GLib.Error as exc:
                logger.debug("ai site open failed for %s: %s", item.target, exc)
        elif _safe_app_target(item.target):
            if not _launch_app_target(item.target):
                logger.debug("ai app did not start: %s", item.target)
        if hasattr(self.app, "collapse"):
            self.app.collapse()

    def _get_app_pixbuf(self, target: str) -> Optional[GdkPixbuf.Pixbuf]:
        if target not in self._app_icons:
            self._app_icons[target] = _load_app_icon(target, int(LOGO_PX * 2))
        return self._app_icons[target]

    # --- Cairo rendering ---

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        if aw <= 4.0 or ah <= 4.0:
            return False

        theme = self._theme()
        area = _RectF(0.0, 0.0, aw, ah)
        if self._area is not None and not _same_area(self._area, area):
            self._motion.clear()
            self._floating = (
                self._drag.key
                if (self._drag is not None and self._drag.active)
                else None
            )
        self._area = area

        if not self._tiles:
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(12.5)
            msg = "No assistants enabled in [ai]"
            ext = cr.text_extents(msg)
            _set_rgba(cr, theme.subtext)
            cr.move_to((aw - ext.x_advance) / 2.0, (ah + ext.height) / 2.0)
            cr.show_text(msg)
            return False

        animate = _animations_enabled()
        now = time.monotonic()
        dt = 0.0 if self._last_step is None else (now - self._last_step)
        keep_animating = self._step_motion(area, dt, animate)
        self._last_step = now if keep_animating else None
        if keep_animating:
            self._ensure_anim_timer()

        count = len(self._tiles)
        is_dragging = self._drag is not None and self._drag.active
        floating_key = self._floating

        # Target drop slot indicator while dragging
        if is_dragging and self._drag is not None and 0 <= self._drag.index < count:
            lift = (
                max(0.0, min(1.0, self._motion[self._drag.key].lift.pos))
                if self._drag.key in self._motion
                else 1.0
            )
            if lift > 0.01:
                slot = tile_rect(self._drag.index, count, area)
                _rounded_rect(cr, slot.x, slot.y, slot.w, slot.h, RADIUS)
                _set_rgba(cr, theme.accent, (16.0 * lift) / 255.0)
                cr.fill_preserve()
                _set_rgba(cr, theme.accent, (96.0 * lift) / 255.0)
                cr.set_line_width(1.25)
                cr.stroke()

        floating_draw: Optional[tuple[Tile, _RectF, float]] = None
        for idx, item in enumerate(self._tiles):
            slot = tile_rect(idx, count, area)
            state = self._motion.get(item.key)
            if state is not None:
                rect = _RectF(state.x.pos, state.y.pos, slot.w, slot.h)
                lift = state.lift.pos
            else:
                rect = slot
                lift = 0.0

            if floating_key == item.key:
                floating_draw = (item, rect, lift)
            else:
                hovered = (not is_dragging) and (self._hover_idx == idx)
                self._draw_tile(cr, theme, item, rect, lift, hovered=hovered)

        if floating_draw is not None:
            item, rect, lift = floating_draw
            self._draw_tile(cr, theme, item, rect, lift, hovered=False)

        return False

    def _draw_tile(
        self,
        cr: cairo.Context,
        theme: Theme,
        item: Tile,
        base: _RectF,
        lift: float,
        *,
        hovered: bool,
    ) -> None:
        clamped_lift = max(0.0, min(1.0, lift))
        cr.save()
        if clamped_lift > 0.01:
            grow = LIFT_GROW * clamped_lift
            rect = _RectF(
                base.x - grow,
                base.y - grow,
                base.w + 2.0 * grow,
                base.h + 2.0 * grow,
            )
            radius = RADIUS + clamped_lift

            # Ambient shadow + contact shadow
            _rounded_rect(
                cr,
                rect.x - 1.5 * clamped_lift,
                rect.y + 5.0 * clamped_lift,
                rect.w + 3.0 * clamped_lift,
                rect.h + 2.0 * clamped_lift,
                radius + 1.0,
            )
            cr.set_source_rgba(0.0, 0.0, 0.0, (24.0 * clamped_lift) / 255.0)
            cr.fill()

            _rounded_rect(cr, rect.x, rect.y + 2.5 * clamped_lift, rect.w, rect.h, radius)
            cr.set_source_rgba(0.0, 0.0, 0.0, (42.0 * clamped_lift) / 255.0)
            cr.fill()

            # Solidified tint backing + lifted highlight
            _rounded_rect(cr, rect.x, rect.y, rect.w, rect.h, radius)
            _set_rgba(cr, theme.tint, (220.0 * clamped_lift) / 255.0)
            cr.fill_preserve()
            alpha = (TILE_ALPHA + 22.0 * clamped_lift) / 255.0
            _set_rgba(cr, theme.text, alpha)
            cr.fill_preserve()

            # Soft top sheen gradient
            sheen = cairo.LinearGradient(rect.x, rect.y, rect.x, rect.y + rect.h * 0.5)
            sheen.add_color_stop_rgba(
                0.0,
                theme.text.r / 255.0,
                theme.text.g / 255.0,
                theme.text.b / 255.0,
                (24.0 * clamped_lift) / 255.0,
            )
            sheen.add_color_stop_rgba(
                1.0,
                theme.text.r / 255.0,
                theme.text.g / 255.0,
                theme.text.b / 255.0,
                0.0,
            )
            cr.set_source(sheen)
            cr.fill_preserve()

            _set_rgba(cr, theme.accent, (130.0 * clamped_lift) / 255.0)
            cr.set_line_width(1.0)
            cr.stroke()
        else:
            rect = base
            radius = RADIUS
            fill_alpha = (TILE_ALPHA + (0x10 if hovered else 0x00)) / 255.0
            _rounded_rect(cr, rect.x, rect.y, rect.w, rect.h, radius)
            _set_rgba(cr, theme.text, fill_alpha)
            cr.fill()

        # Centered emblem + label (scales down gracefully if panel height is compact)
        max_logo = max(16.0, rect.h - LABEL_H - 12.0)
        logo_size = min(LOGO_PX + 2.0 * clamped_lift, max_logo)
        gap = min(SPACE, max(4.0, (rect.h - logo_size - LABEL_H) * 0.35))
        top_y = rect.y + max(2.0, (rect.h - logo_size - gap - LABEL_H) / 2.0)
        lx = rect.x + (rect.w - logo_size) / 2.0
        ly = top_y

        if item.face_kind == "brand" and item.brand_key in _BRAND_MAP:
            self._draw_brand_badge(cr, _BRAND_MAP[item.brand_key], lx, ly, logo_size)
        elif item.face_kind == "app":
            pixbuf = self._get_app_pixbuf(item.target)
            if pixbuf is not None:
                pw, ph = float(pixbuf.get_width()), float(pixbuf.get_height())
                if pw > 0.0 and ph > 0.0:
                    scale = min(logo_size / pw, logo_size / ph)
                    dw, dh = pw * scale, ph * scale
                    cr.save()
                    cr.translate(lx + (logo_size - dw) / 2.0, ly + (logo_size - dh) / 2.0)
                    cr.scale(scale, scale)
                    Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0.0, 0.0)
                    cr.paint()
                    cr.restore()
            else:
                self._draw_fallback_badge(cr, theme.subtext, lx, ly, logo_size, "◆")
        else:
            self._draw_fallback_badge(cr, theme.accent, lx, ly, logo_size, "◎")

        # Assistant name
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(11.0)
        label = _ellipsize(cr, item.name, rect.w - 8.0)
        ext = cr.text_extents(label)
        _set_rgba(cr, theme.text)
        tx = rect.x + (rect.w - ext.x_advance) / 2.0 - ext.x_bearing
        ty = top_y + logo_size + gap + 11.5
        cr.move_to(tx, ty)
        cr.show_text(label)
        cr.restore()

    @staticmethod
    def _draw_brand_badge(
        cr: cairo.Context,
        brand: _LinkDef,
        x: float,
        y: float,
        size: float,
    ) -> None:
        _rounded_rect(cr, x, y, size, size, size * 0.30)
        cr.set_source_rgb(*brand.badge_bg)
        cr.fill()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        glyph = brand.monogram
        font_sz = size * (0.44 if len(glyph) > 1 else 0.56)
        cr.set_font_size(font_sz)
        ext = cr.text_extents(glyph)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.96)
        gx = x + (size - ext.x_advance) / 2.0 - ext.x_bearing
        gy = y + (size - ext.height) / 2.0 - ext.y_bearing
        cr.move_to(gx, gy)
        cr.show_text(glyph)

    @staticmethod
    def _draw_fallback_badge(
        cr: cairo.Context,
        colour: Rgba,
        x: float,
        y: float,
        size: float,
        symbol: str,
    ) -> None:
        _rounded_rect(cr, x, y, size, size, size * 0.30)
        _set_rgba(cr, colour, 0.25)
        cr.fill_preserve()
        _set_rgba(cr, colour, 0.70)
        cr.set_line_width(1.2)
        cr.stroke()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size * 0.50)
        ext = cr.text_extents(symbol)
        _set_rgba(cr, _WHITE, 0.95)
        cr.move_to(
            x + (size - ext.x_advance) / 2.0 - ext.x_bearing,
            y + (size - ext.height) / 2.0 - ext.y_bearing,
        )
        cr.show_text(symbol)

    # --- Pointer & drag callbacks ---

    def _hit_index(self, px: float, py: float) -> Optional[int]:
        if self._area is None:
            return None
        count = len(self._tiles)
        for idx in range(count):
            if tile_rect(idx, count, self._area).contains(px, py):
                return idx
        return None

    def _is_touch_event(self, event: Gdk.EventButton) -> bool:
        device = event.get_source_device()
        return device is not None and device.get_source() == Gdk.InputSource.TOUCHSCREEN

    def _on_button_press(self, _widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1 or self._area is None:
            return False
        idx = self._hit_index(event.x, event.y)
        if idx is None:
            return False

        # On touchscreens, keep single tap launching simple without reorder drag.
        if self._is_touch_event(event) or len(self._tiles) <= 1:
            self._touch_idx = idx
            return True

        slot = tile_rect(idx, len(self._tiles), self._area)
        key = self._tiles[idx].key
        state = self._motion.get(key)
        rx, ry = (state.x.pos, state.y.pos) if state is not None else (slot.x, slot.y)
        before = [item.key for item in self._tiles]
        self._drag = _Drag(
            key=key,
            index=idx,
            before=before,
            origin=(event.x, event.y),
            grab=(event.x - rx, event.y - ry),
            pointer=(event.x, event.y),
            active=False,
        )
        return True

    def _on_motion(self, widget: Gtk.DrawingArea, event: Gdk.EventMotion) -> bool:
        if self._drag is None:
            hit = self._hit_index(event.x, event.y)
            self._set_cursor("pointer" if hit is not None else "default")
            if hit != self._hover_idx:
                self._hover_idx = hit
                widget.queue_draw()
            return False

        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self._cancel_drag()
            self._set_cursor("default")
            self._reset_motion()
            widget.queue_draw()
            return False

        if self._area is None:
            return False
        drag = self._drag
        drag.pointer = (event.x, event.y)
        if not drag.active and math.hypot(
            event.x - drag.origin[0], event.y - drag.origin[1]
        ) >= DRAG_START_PX:
            drag.active = True
            self._hover_idx = None
            self._set_cursor("grabbing")
            count = len(self._tiles)
            for idx, item in enumerate(self._tiles):
                slot = tile_rect(idx, count, self._area)
                self._motion.setdefault(item.key, _Motion.at(slot.x, slot.y))
            self._floating = drag.key
            self._last_step = time.monotonic()
            if _animations_enabled():
                self._ensure_anim_timer()

        if drag.active:
            self._update_drag_order(self._area)
            widget.queue_draw()
        return True

    def _on_button_release(self, widget: Gtk.DrawingArea, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False

        if self._touch_idx is not None:
            idx = self._touch_idx
            self._touch_idx = None
            if self._area is not None and 0 <= idx < len(self._tiles):
                if tile_rect(idx, len(self._tiles), self._area).contains(event.x, event.y):
                    self._open_tile(idx)
            return True

        drag = self._drag
        if drag is None:
            return False

        if drag.active and self._area is not None:
            drag.pointer = (event.x, event.y)
            self._update_drag_order(self._area)

        self._drag = None
        hit = self._hit_index(event.x, event.y)
        self._set_cursor("pointer" if hit is not None else "default")

        if not drag.active:
            if (
                self._area is not None
                and 0 <= drag.index < len(self._tiles)
                and tile_rect(drag.index, len(self._tiles), self._area).contains(
                    event.x, event.y
                )
            ):
                self._open_tile(drag.index)
            return True

        self._floating = drag.key
        animate = _animations_enabled()
        if animate:
            if self._last_step is None:
                self._last_step = time.monotonic()
            self._ensure_anim_timer()
        else:
            self._last_step = None

        shown = [item.key for item in self._tiles]
        if shown != drag.before:
            cfg = getattr(self.app, "config", None)
            existing_order = list(cfg.ai.order) if cfg is not None else []
            new_order = reordered(existing_order, shown)
            if _save_ai_order(new_order) and hasattr(self.app, "reload_config"):
                self.app.reload_config()

        widget.queue_draw()
        return True

    def _on_leave(self, widget: Gtk.DrawingArea, _event: Any) -> bool:
        if self._drag is None:
            self._set_cursor("default")
            if self._hover_idx is not None:
                self._hover_idx = None
                widget.queue_draw()
        return False

    def _on_grab_broken(self, widget: Gtk.DrawingArea, _event: Any) -> bool:
        if self._drag is not None:
            self._cancel_drag()
            self._reset_motion()
            widget.queue_draw()
        self._set_cursor("default")
        self._touch_idx = None
        return False
