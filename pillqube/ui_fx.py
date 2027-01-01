"""Visual effects, spring physics, and Cairo painters for Pillqube."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

import cairo

from pillqube.core.config import Rgba

OMEGA_MORPH = 22.0
OMEGA_POPUP = 28.0
OMEGA_DOT = 26.0
MAX_DT = 0.05
REST_POS = 0.15
REST_VEL = 3.0


@dataclass
class Spring:
    """Critically damped, framerate-independent 1D spring."""

    pos: float = 0.0
    vel: float = 0.0

    def snap(self, target: float) -> None:
        self.pos = float(target)
        self.vel = 0.0

    def step(
        self,
        target: float,
        omega: float = OMEGA_MORPH,
        dt: float = 0.016,
        rest_dist: float = REST_POS,
        rest_vel: float = REST_VEL,
    ) -> bool:
        clamped_dt = max(0.0, min(MAX_DT, float(dt)))
        decay = math.exp(-omega * clamped_dt)
        diff = self.pos - float(target)
        carry = (self.vel + omega * diff) * clamped_dt
        self.pos = float(target) + (diff + carry) * decay
        self.vel = (self.vel - omega * carry) * decay
        moving = abs(self.pos - float(target)) > rest_dist or abs(self.vel) > rest_vel
        if not moving:
            self.snap(target)
        return moving


def _trace_floating_pill(
    cr: cairo.Context,
    w: float,
    h: float,
    radius: float,
) -> None:
    if w <= 0.0 or h <= 0.0:
        return
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(w - r, r, r, -math.pi / 2.0, 0.0)
    cr.arc(w - r, h - r, r, 0.0, math.pi / 2.0)
    cr.arc(r, h - r, r, math.pi / 2.0, math.pi)
    cr.arc(r, r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _trace_hanging_notch(
    cr: cairo.Context,
    w: float,
    h: float,
    radius: float,
    ear: float,
) -> None:
    """Trace a top-anchored notch with concave outer shoulders ("ears")."""
    if w <= 0.0 or h <= 0.0:
        return
    e = max(0.0, min(ear, w * 0.25, h * 0.75))
    inner_w = max(1.0, w - 2.0 * e)
    r = max(0.0, min(radius, inner_w / 2.0, max(0.0, h - e)))

    cr.new_path()
    cr.move_to(0.0, 0.0)
    if e > 0.5:
        cr.curve_to(e * 0.55, 0.0, e, e * 0.45, e, e)
    else:
        cr.line_to(e, 0.0)

    cr.line_to(e, h - r)
    if r > 0.0:
        cr.arc_negative(e + r, h - r, r, math.pi, math.pi / 2.0)
    cr.line_to(w - e - r, h)
    if r > 0.0:
        cr.arc_negative(w - e - r, h - r, r, math.pi / 2.0, 0.0)
    cr.line_to(w - e, e)

    if e > 0.5:
        cr.curve_to(w - e, e * 0.45, w - e * 0.55, 0.0, w, 0.0)
    else:
        cr.line_to(w, 0.0)
    cr.close_path()


def paint_island_backdrop(
    cr: cairo.Context,
    w: float,
    h: float,
    radius: float,
    tint: Rgba,
    accent: Rgba,
    text_col: Rgba,
    *,
    hanging: bool = True,
    ear: float = 12.0,
    music_tint: Optional[Rgba] = None,
    slim: bool = False,
) -> None:
    """Clear the transparent RGBA surface and paint the island shape with tint and sheen."""
    cr.save()
    cr.set_operator(cairo.OPERATOR_CLEAR)
    cr.paint()
    cr.restore()

    if w <= 1.0 or h <= 1.0:
        return

    cr.save()
    if slim:
        _trace_floating_pill(cr, w, h, h / 2.0)
        base = music_tint if music_tint is not None else tint
        alpha = 0.88 if music_tint is not None else max(0.55, tint.a / 255.0)
        cr.set_source_rgba(base.r / 255.0, base.g / 255.0, base.b / 255.0, alpha)
        cr.fill()
        cr.restore()
        return

    if hanging and ear > 0.5:
        _trace_hanging_notch(cr, w, h, radius, ear)
    else:
        _trace_floating_pill(cr, w, h, radius)

    # Base tint fill
    cr.set_source_rgba(tint.r / 255.0, tint.g / 255.0, tint.b / 255.0, tint.a / 255.0)
    cr.fill_preserve()

    # Optional subtle music album-art glow while collapsed
    if music_tint is not None:
        glow = cairo.RadialGradient(w * 0.18, h * 0.5, 4.0, w * 0.18, h * 0.5, w * 0.72)
        glow.add_color_stop_rgba(
            0.0, music_tint.r / 255.0, music_tint.g / 255.0, music_tint.b / 255.0, 0.30
        )
        glow.add_color_stop_rgba(
            1.0, music_tint.r / 255.0, music_tint.g / 255.0, music_tint.b / 255.0, 0.0
        )
        cr.set_source(glow)
        cr.fill_preserve()

    # Soft top sheen highlight
    sheen = cairo.LinearGradient(0.0, 0.0, 0.0, h * 0.55)
    sheen.add_color_stop_rgba(
        0.0, text_col.r / 255.0, text_col.g / 255.0, text_col.b / 255.0, 0.09
    )
    sheen.add_color_stop_rgba(
        1.0, text_col.r / 255.0, text_col.g / 255.0, text_col.b / 255.0, 0.0
    )
    cr.set_source(sheen)
    cr.fill_preserve()

    # Hairline rim stroke
    rim = accent if music_tint is not None else text_col
    rim_alpha = 0.22 if music_tint is not None else 0.14
    cr.set_source_rgba(rim.r / 255.0, rim.g / 255.0, rim.b / 255.0, rim_alpha)
    cr.set_line_width(1.0)
    cr.stroke()
    cr.restore()


def paint_equalizer_bars(
    cr: cairo.Context,
    w: float,
    h: float,
    phase: float,
    playing: bool,
    colour: Rgba,
) -> None:
    """Draw 4 compact rounded equaliser bars for the closed music pill."""
    count = 4
    gap = 2.2
    bar_w = max(2.0, (w - gap * (count - 1)) / count)
    min_h = max(3.0, h * 0.20)
    max_h = max(min_h + 1.0, h * 0.88)

    cr.save()
    cr.set_source_rgba(colour.r / 255.0, colour.g / 255.0, colour.b / 255.0, 0.95)
    for idx in range(count):
        if playing:
            wave = (
                math.sin(phase * 6.5 + idx * 1.35) * 0.5
                + math.sin(phase * 3.7 + idx * 2.1) * 0.35
                + 0.5
            )
            level = max(0.08, min(1.0, wave * 0.72 + 0.18))
        else:
            level = 0.18 + 0.06 * (idx % 2)

        bh = min_h + (max_h - min_h) * level
        bx = idx * (bar_w + gap)
        by = (h - bh) / 2.0
        r = min(bar_w / 2.0, bh / 2.0)

        cr.new_sub_path()
        cr.arc(bx + bar_w - r, by + r, r, -math.pi / 2.0, 0.0)
        cr.arc(bx + bar_w - r, by + bh - r, r, 0.0, math.pi / 2.0)
        cr.arc(bx + r, by + bh - r, r, math.pi / 2.0, math.pi)
        cr.arc(bx + r, by + r, r, math.pi, 1.5 * math.pi)
        cr.close_path()
        cr.fill()
    cr.restore()
