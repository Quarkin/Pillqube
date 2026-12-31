"""Desktop accent colour reading and contrast adjustment for Pillqube."""

from __future__ import annotations

import logging
from typing import Optional

from pillqube.core.config import (
    Config,
    Rgba,
    WALLPAPER_THEME,
    _DEFAULT_ACCENT,
    _get_system_accent,
    set_system_accent,
)

logger = logging.getLogger(__name__)

# Minimum relative luminance so dark ink drawn on accent surfaces stays readable (~3:1).
MIN_FOR_INK = 0.136
# Target contrast ratio for accent-coloured text against a theme's tint.
TEXT_CONTRAST = 4.5

_GTK_ACCENT_TOKENS = (
    "accent_bg_color",
    "accent_color",
    "theme_selected_bg_color",
)

_probed = False


def set_accent(colour: Optional[Rgba]) -> bool:
    """Cache ``colour`` for future config parses; return True if it changed."""
    global _probed
    _probed = True
    return set_system_accent(colour)


def read() -> Optional[Rgba]:
    """Read the current GTK 3 theme accent colour, or None if unavailable."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, Gtk
    except (ImportError, ValueError):
        return None

    if Gdk.Display.get_default() is None:
        return None

    probe_widget = None
    try:
        probe_widget = Gtk.Label()
        ctx = probe_widget.get_style_context()
        for token in _GTK_ACCENT_TOKENS:
            found, colour = ctx.lookup_color(token)
            if found and colour.alpha > 0.0:
                r = max(0, min(255, round(colour.red * 255)))
                g = max(0, min(255, round(colour.green * 255)))
                b = max(0, min(255, round(colour.blue * 255)))
                return Rgba(r, g, b, 255)
    except Exception as exc:  # noqa: BLE001
        logger.debug("desktop accent lookup failed: %s", exc)
    finally:
        if probe_widget is not None:
            probe_widget.destroy()
    return None


def get_accent() -> Optional[Rgba]:
    """Return the cached desktop accent, probing the theme once if unset."""
    global _probed
    cached = _get_system_accent()
    if cached is not None:
        return cached
    if not _probed:
        _probed = True
        detected = read()
        set_system_accent(detected)
        return detected
    return None


def refresh() -> bool:
    """Re-read the desktop accent colour now; return True if it changed."""
    return set_accent(read())


def _linearize(channel: int) -> float:
    v = channel / 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def luminance(colour: Rgba) -> float:
    """Return WCAG relative luminance from 0.0 (black) to 1.0 (white)."""
    return (
        0.2126 * _linearize(colour.r)
        + 0.7152 * _linearize(colour.g)
        + 0.0722 * _linearize(colour.b)
    )


def _mix(a: Rgba, b: Rgba, t: float) -> Rgba:
    def lerp(x: int, y: int) -> int:
        return max(0, min(255, round(x + (y - x) * t)))

    return Rgba(lerp(a.r, b.r), lerp(a.g, b.g), lerp(a.b, b.b), 255)


def readable_on(accent: Rgba, background: Rgba) -> Rgba:
    """Lighten or darken ``accent`` so it reads on ``background`` and holds dark ink."""
    bg_l = luminance(background)
    if bg_l < 0.4:
        lo = max(TEXT_CONTRAST * (bg_l + 0.05) - 0.05, MIN_FOR_INK)
        hi = 1.0
    else:
        lo = MIN_FOR_INK
        hi = max((bg_l + 0.05) / TEXT_CONTRAST - 0.05, MIN_FOR_INK)

    level = luminance(accent)
    if level < lo:
        toward = Rgba(255, 255, 255, 255)
        is_ok = lambda val: val >= lo
    elif level > hi:
        toward = Rgba(0, 0, 0, 255)
        is_ok = lambda val: val <= hi
    else:
        return Rgba(accent.r, accent.g, accent.b, 255)

    for step in range(1, 51):
        candidate = _mix(accent, toward, step / 50.0)
        if is_ok(luminance(candidate)):
            return candidate
    return toward


def apply(
    cfg: Config,
    explicit_themes: set[str],
    explicit_accent_themes: set[str],
) -> None:
    """Apply the desktop accent to themes that do not define one of their own."""
    if not cfg.general.system_accent:
        return
    desktop_accent = get_accent()
    if desktop_accent is None:
        return
    for name, theme in list(cfg.themes.items()):
        # Wallpaper keeps its picture-derived colour; themes with an explicit
        # accent and built-ins with a custom non-default accent stay untouched.
        chooses_own = (
            name in explicit_accent_themes
            or name == WALLPAPER_THEME
            or (name not in explicit_themes and theme.accent != _DEFAULT_ACCENT)
        )
        if not chooses_own:
            cfg.themes[name] = theme.with_accent(
                readable_on(desktop_accent, theme.tint)
            )
