"""Cairo visual effects and critically damped spring physics for Pillqube."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

import cairo

from pillqube.core.config import Rgba

OMEGA_MORPH = 22.0
OMEGA_POPUP = 28.0
_MAX_DT = 0.05
_REST_POS = 0.25
_REST_VEL = 1.5


@dataclass
class Spring:
    """Critically damped spring for framerate-independent size and radius morphing."""

    pos: float = 0.0
    vel: float = 0.0

    def snap(self, target: float) -> None:
        self.pos = float(target)
        self.vel = 0.0

    def step(
        self,
        target: float,
        *,
        omega: float = OMEGA_MORPH,
        dt: float = 0.016,
    ) -> bool:
        clamped_dt = max(0.0, min(_MAX_DT, float(dt)))
        decay = math.exp(-omega * clamped_dt)
        diff = self.pos - float(target)
        carry = (self.vel + omega * diff) * clamped_dt
        self.pos = float(target) + (diff + carry) * decay
        self.vel = (self.vel - omega * carry) * decay
        moving = abs(self.pos - float(target)) > _REST_POS or abs(self.vel) > _REST_VEL
        if not moving:
            self.snap(target)
        return moving


def _trace_floating_pill(
    cr: cairo.Context,
    w: float,
    h: float,
    radius: float,
) -> None:
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    cr.new_path()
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
    e = max(0.0, min(ear, w * 0.25, h * 0.5))
    r = max(0.0, min(radius, max(0.0, (w - 2.0 * e) / 2.0), max(0.0, h - e)))

    cr.new_path()
    # Top edge including curved shoulders
    cr.move_to(0.0, 0.0)
    cr.line_to(w, 0.0)
    # Right concave shoulder into the hanging body
    cr.curve_to(w - e * 0.45, 0.0, w - e, e * 0.35, w - e, e)
    # Right vertical side down to bottom-right corner
    cr.line_to(w - e, h - r)
    cr.arc(w - e - r, h - r, r, 0.0, math.pi / 2.0)
    # Bottom edge to bottom-left corner
    cr.line_to(e + r, h)
    cr.arc(e + r, h - r, r, math.pi / 2.0, math.pi)
    # Left vertical side back up to left concave shoulder
    cr.line_to(e, e)
    cr.curve_to(e, e * 0.35, e * 0.45, 0.0, 0.0, 0.0)
    cr.close_path()


def _blend_rgb(base: Rgba, overlay: Rgba, amount: float) -> tuple[float, float, float]:
    t = max(0.0, min(1.0, amount))
    r = (base.r * (1.0 - t) + overlay.r * t) / 255.0
    g = (base.g * (1.0 - t) + overlay.g * t) / 255.0
    b = (base.b * (1.0 - t) + overlay.b * t) / 255.0
    return (r, g, b)


def paint_island_backdrop(
    cr: cairo.Context,
    w: float,
    h: float,
    radius: float,
    tint: Rgba,
    accent: Rgba,
    text: Rgba,
    *,
    hanging: bool = True,
    ear: float = 12.0,
    music_tint: Optional[Rgba] = None,
    slim: bool = False,
) -> None:
    """Clear the transparent GTK surface and draw the island pill or hanging notch."""
    cr.save()
    cr.set_operator(cairo.OPERATOR_CLEAR)
    cr.paint()
    cr.restore()

    if w <= 1.0 or h <= 1.0:
        return

    cr.save()
    if hanging and not slim and ear > 0.5:
        _trace_hanging_notch(cr, w, h, radius, ear)
    else:
        _trace_floating_pill(cr, w, h, radius)

    alpha = tint.a / 255.0
    if slim:
        alpha = max(alpha, 0.88)

    if music_tint is not None:
        r, g, b = _blend_rgb(tint, music_tint, 0.28)
    else:
        r, g, b = tint.r / 255.0, tint.g / 255.0, tint.b / 255.0

    cr.set_source_rgba(r, g, b, alpha)
    cr.fill_preserve()

    # Subtle top sheen for glass depth
    if not slim:
        sheen = cairo.LinearGradient(0.0, 0.0, 0.0, h * 0.55)
        sheen.add_color_stop_rgba(
            0.0,
            text.r / 255.0,
            text.g / 255.0,
            text.b / 255.0,
            0.09,
        )
        sheen.add_color_stop_rgba(
            1.0,
            text.r / 255.0,
            text.g / 255.0,
            text.b / 255.0,
            0.0,
        )
        cr.set_source(sheen)
        cr.fill_preserve()

    # Crisp inner hairline border (accent glow when music tint is active on slim line)
    if slim and music_tint is not None:
        cr.set_source_rgba(
            music_tint.r / 255.0,
            music_tint.g / 255.0,
            music_tint.b / 255.0,
            0.85,
        )
        cr.set_line_width(1.25)
    else:
        border_col = music_tint if music_tint is not None else accent
        border_alpha = 0.26 if music_tint is not None else 0.14
        cr.set_source_rgba(
            border_col.r / 255.0,
            border_col.g / 255.0,
            border_col.b / 255.0,
            border_alpha,
        )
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
    """Draw 4 rounded animated equalizer bars for the closed music pill."""
    if w <= 4.0 or h <= 4.0:
        return

    bar_count = 4
    gap = 2.2
    bar_w = max(2.0, (w - gap * (bar_count - 1)) / float(bar_count))
    total_w = bar_count * bar_w + (bar_count - 1) * gap
    start_x = (w - total_w) / 2.0
    max_h = max(4.0, h - 2.0)

    freqs = (5.2, 7.1, 6.0, 4.6)
    offsets = (0.0, 1.4, 2.7, 4.1)

    cr.save()
    cr.set_source_rgba(
        colour.r / 255.0,
        colour.g / 255.0,
        colour.b / 255.0,
        0.95 if playing else 0.45,
    )

    for idx in range(bar_count):
        if playing:
            wave = 0.5 + 0.5 * math.sin(phase * freqs[idx] + offsets[idx])
            frac = 0.28 + 0.72 * wave
        else:
            frac = 0.22
        bh = max(3.0, max_h * frac)
        bx = start_x + idx * (bar_w + gap)
        by = (h - bh) / 2.0
        rad = min(bar_w / 2.0, bh / 2.0)

        cr.new_sub_path()
        cr.arc(bx + bar_w - rad, by + rad, rad, -math.pi / 2.0, 0.0)
        cr.arc(bx + bar_w - rad, by + bh - rad, rad, 0.0, math.pi / 2.0)
        cr.arc(bx + rad, by + bh - rad, rad, math.pi / 2.0, math.pi)
        cr.arc(bx + rad, by + rad, rad, math.pi, 1.5 * math.pi)
        cr.close_path()
        cr.fill()

    cr.restore()
