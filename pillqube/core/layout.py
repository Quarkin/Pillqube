"""Pure island geometry: monitor placement and per-state sizing for Pillqube."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional

from pillqube.core.config import CLOSED_H, CLOSED_W, IslandCfg, Shape
from pillqube.core.constants import OPEN_WIDTH_MIN as _OPEN_WIDTH_MIN

# Logical pixel constants shared across states.
LEVEL_SIZE: tuple[float, float] = (230.0, 38.0)
POPUP_SIZE: tuple[float, float] = (380.0, 60.0)
IDLE_WIDTH: float = 148.0
IDLE_HEIGHT: float = 30.0
MUSIC_TITLE_W: float = 150.0
OPEN_WIDTH_MIN: float = float(_OPEN_WIDTH_MIN)
SLIM_H_MIN: float = 2.0
SLIM_H_MAX: float = 12.0
SHOULDER_PX: float = 12.0
RESERVE_GAP_PX: float = 4.0


def _round_px(value: float) -> int:
    """Round half away from zero to avoid .5 pixel jitter across display scales."""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class RectI:
    """Integer screen rectangle in physical pixels (right/bottom exclusive)."""

    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0

    @classmethod
    def from_xywh(cls, x: int, y: int, w: int, h: int) -> RectI:
        """Build a RectI from origin and size (matching GDK monitor geometry)."""
        return cls(left=x, top=y, right=x + w, bottom=y + h)

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def union(self, other: RectI) -> RectI:
        return RectI(
            left=min(self.left, other.left),
            top=min(self.top, other.top),
            right=max(self.right, other.right),
            bottom=max(self.bottom, other.bottom),
        )


@dataclass(frozen=True)
class RectF:
    """Float rectangle in logical pixels relative to the island content."""

    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h

    def inset(self, distance: float) -> RectF:
        return RectF(
            x=self.x + distance,
            y=self.y + distance,
            w=max(0.0, self.w - 2.0 * distance),
            h=max(0.0, self.h - 2.0 * distance),
        )

    def centred_pixels(self, px_w: int, px_h: int, scale: float) -> RectF:
        """Place a bitmap at its native pixel size, centred and snapped to pixels."""
        if scale <= 0.0:
            raise ValueError(f"scale must be positive, got {scale}")
        w = px_w / scale
        h = px_h / scale

        def _snap(coord: float) -> float:
            return _round_px(coord * scale) / scale

        return RectF(
            x=_snap(self.x + (self.w - w) / 2.0),
            y=_snap(self.y + (self.h - h) / 2.0),
            w=w,
            h=h,
        )


class SizeClass(str, Enum):
    """Visual size states of the island."""

    SLIM = "slim"
    IDLE = "idle"
    COLLAPSED = "collapsed"
    MUSIC = "music"
    LEVEL = "level"
    POPUP = "popup"
    EXPANDED = "expanded"

    def is_popup(self) -> bool:
        return self in (SizeClass.LEVEL, SizeClass.POPUP)


ALL_SIZE_CLASSES: tuple[SizeClass, ...] = (
    SizeClass.SLIM,
    SizeClass.IDLE,
    SizeClass.COLLAPSED,
    SizeClass.MUSIC,
    SizeClass.LEVEL,
    SizeClass.POPUP,
    SizeClass.EXPANDED,
)


def shoulder_width(cfg: IslandCfg, size: SizeClass) -> float:
    """Curved shoulder width for a hanging top notch (omitted in slim state)."""
    if cfg.shape is Shape.HANGING and size is not SizeClass.SLIM:
        return SHOULDER_PX
    return 0.0


def island_size(cfg: IslandCfg, size: SizeClass) -> tuple[float, float]:
    """Return the island (width, height) in logical pixels for a given state."""
    if size is SizeClass.SLIM:
        return (cfg.slim_w, _clamp(cfg.slim_h, SLIM_H_MIN, SLIM_H_MAX))

    if size is SizeClass.IDLE:
        clock_scale = cfg.clock_scale()
        shoulders = 2.0 * shoulder_width(cfg, size)
        more_w = max(0.0, cfg.collapsed_w - CLOSED_W)
        more_h = max(0.0, cfg.collapsed_h - CLOSED_H)
        if clock_scale <= 1.0:
            return (
                min(IDLE_WIDTH + shoulders + more_w, cfg.collapsed_w),
                min(IDLE_HEIGHT + more_h, cfg.collapsed_h),
            )
        # Enlarged idle clock can grow past the default collapsed size,
        # capped to the open island bounds.
        max_w = max(cfg.expanded_w, OPEN_WIDTH_MIN)
        return (
            min(IDLE_WIDTH * clock_scale + shoulders + more_w, max_w),
            min(IDLE_HEIGHT * clock_scale + more_h, cfg.expanded_h),
        )

    if size is SizeClass.COLLAPSED:
        return (cfg.collapsed_w, cfg.collapsed_h)

    if size is SizeClass.MUSIC:
        max_w = max(cfg.expanded_w, OPEN_WIDTH_MIN)
        return (min(cfg.collapsed_w + MUSIC_TITLE_W, max_w), cfg.collapsed_h)

    if size in (SizeClass.LEVEL, SizeClass.POPUP):
        base_w, base_h = LEVEL_SIZE if size is SizeClass.LEVEL else POPUP_SIZE
        return (min(base_w + 2.0 * shoulder_width(cfg, size), cfg.expanded_w), base_h)

    # SizeClass.EXPANDED
    return (max(cfg.expanded_w, OPEN_WIDTH_MIN), cfg.expanded_h)


def island_rect(monitor: RectI, scale: float, cfg: IslandCfg, size: SizeClass) -> RectI:
    """Compute the island's centred top screen rectangle for ``size``."""
    w_logical, h_logical = island_size(cfg, size)
    w = _round_px(w_logical * scale)
    h = _round_px(h_logical * scale)

    if size is SizeClass.SLIM or cfg.shape is Shape.HANGING:
        top = monitor.top
    else:
        top = monitor.top + _round_px(cfg.top_offset * scale)

    left = monitor.left + int((monitor.width - w) / 2)
    return RectI(left=left, top=top, right=left + w, bottom=top + h)


def below_top_bar(screen: RectI, workarea: RectI, clear: int) -> RectI:
    """Shift the usable area below a top desktop panel plus ``clear`` pixels."""
    held = workarea.top - screen.top
    # Only treat strips up to a quarter of screen height as desktop panels.
    if 0 < held <= screen.height // 4:
        return RectI(
            left=screen.left,
            top=workarea.top + clear,
            right=screen.right,
            bottom=screen.bottom,
        )
    return screen


def reserved_strip(monitor: RectI, scale: float, cfg: IslandCfg) -> RectI:
    """Top screen-wide strip to reserve (e.g., via X11 struts) when ``reserve`` is on."""
    closed = island_rect(monitor, scale, cfg, SizeClass.COLLAPSED)
    return RectI(
        left=monitor.left,
        top=monitor.top,
        right=monitor.right,
        bottom=closed.bottom + _round_px(RESERVE_GAP_PX * scale),
    )


def island_space(
    screen: RectI,
    workarea: Optional[RectI],
    clear: int,
    keeping_room: bool,
) -> RectI:
    """Return the usable placement rectangle for the island on a monitor."""
    if workarea is not None and not keeping_room:
        return below_top_bar(screen, workarea, clear)
    return screen


def frame_rect(monitor: RectI, scale: float, cfg: IslandCfg) -> RectI:
    """Bounding window rectangle covering every island size without repositioning."""
    bounds = island_rect(monitor, scale, cfg, ALL_SIZE_CLASSES[0])
    for size in ALL_SIZE_CLASSES[1:]:
        bounds = bounds.union(island_rect(monitor, scale, cfg, size))
    return bounds


def corner_radius(cfg: IslandCfg, size: SizeClass, scale: float) -> float:
    """Corner radius in physical pixels, capped at half the island height."""
    _, h = island_size(cfg, size)
    if size in (SizeClass.SLIM, SizeClass.IDLE, SizeClass.COLLAPSED, SizeClass.MUSIC):
        radius = cfg.radius_collapsed
    else:
        radius = cfg.radius_expanded
    return min(radius, h / 2.0) * scale
