"""Pure island visibility, resting size, click-through, and hover-dwell logic."""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pillqube.core.config import Dodge, Idle, IslandCfg, OpenOn
from pillqube.core.layout import RectI, SizeClass


class Presence(str, Enum):
    """How the closed island should behave for the active monitor state."""

    HIDDEN = "hidden"
    FULLSCREEN_CLOCK = "fullscreen_clock"
    SLIM = "slim"
    NORMAL = "normal"

    def blocks_island(self) -> bool:
        """Return True while fullscreen suppression blocks popups and hover-expand."""
        return self in (Presence.HIDDEN, Presence.FULLSCREEN_CLOCK)


class ToggleDecision(str, Enum):
    EXPAND = "expand"
    COLLAPSE = "collapse"
    IGNORE = "ignore"


def presence(fullscreen: bool, maximized: bool, cfg: IslandCfg) -> Presence:
    """Decide island presence from fullscreen/maximized window state and config."""
    if fullscreen:
        if cfg.fullscreen_clock:
            return Presence.FULLSCREEN_CLOCK
        if cfg.hide_in_fullscreen:
            return Presence.HIDDEN
    if (fullscreen or maximized) and cfg.dodge is Dodge.SLIM:
        return Presence.SLIM
    return Presence.NORMAL


def should_pin_lyrics(
    pres: Presence,
    live: bool,
    has_lyrics: bool,
    pinned: bool,
    music_line: bool,
) -> bool:
    """Keep the island wide over a maximized window only for synced lyrics."""
    return (
        pres is Presence.SLIM
        and live
        and has_lyrics
        and pinned
        and (not music_line)
    )


def rest_size_for(
    pres: Presence,
    live: bool,
    idle: Idle,
    music_line: bool,
    music_title: bool,
    pin_lyrics: bool = False,
) -> SizeClass:
    """Return the closed island size class for the current state."""
    if pres is Presence.FULLSCREEN_CLOCK:
        return SizeClass.IDLE
    if pres is Presence.SLIM and live and pin_lyrics and (not music_line):
        return SizeClass.MUSIC
    if pres is Presence.SLIM or (
        (not live) and idle in (Idle.LINE, Idle.HIDDEN)
    ):
        return SizeClass.SLIM
    if live and music_line:
        return SizeClass.SLIM
    if live and music_title:
        return SizeClass.MUSIC
    if (not live) and idle is Idle.CLOCK:
        return SizeClass.IDLE
    return SizeClass.COLLAPSED


def rest_size(
    pres: Presence,
    live: bool,
    idle: Idle,
    music_line: bool,
    music_title: bool,
) -> SizeClass:
    """Return the closed island size class without pinned lyrics."""
    return rest_size_for(pres, live, idle, music_line, music_title, False)


def unseen(size: SizeClass, live: bool, idle: Idle) -> bool:
    """Return True when the closed island should render completely invisible."""
    return size is SizeClass.SLIM and (not live) and idle is Idle.HIDDEN


def opens_on_hover(open_on: OpenOn) -> bool:
    """Return True when pointing at the closed island opens it."""
    return open_on is OpenOn.HOVER


def closed_click_through(
    open_on: OpenOn,
    has_popup: bool,
    idle_hidden: bool,
) -> bool:
    """Return True when pointer clicks should pass straight through to windows below."""
    return idle_hidden or ((not has_popup) and opens_on_hover(open_on))


def toggle_action(is_open: bool, paused: bool) -> ToggleDecision:
    """Decide what a toggle hotkey should do given open and paused states."""
    if paused:
        return ToggleDecision.IGNORE
    return ToggleDecision.COLLAPSE if is_open else ToggleDecision.EXPAND


class HoverDwell:
    """Tracks how long the pointer has stayed over the closed island.

    Fires once per stay after ``delay_ms``. After the island closes, call
    ``block_until_leave`` so the resting pointer does not reopen it immediately.
    """

    def __init__(self) -> None:
        self._since: Optional[int] = None
        self._fired: bool = False
        self._blocked: bool = False

    def reset(self) -> None:
        self._since = None
        self._fired = False
        self._blocked = False

    def block_until_leave(self) -> None:
        self._blocked = True

    def update(self, inside: bool, now_ms: int, delay_ms: int) -> bool:
        if not inside:
            self.reset()
            return False
        if self._blocked:
            return False
        if self._since is None:
            self._since = now_ms
        if (not self._fired) and (now_ms - self._since >= max(0, int(delay_ms))):
            self._fired = True
            return True
        return False


def hover_zone(window: RectI, monitor_top: int) -> RectI:
    """Hot zone while open: island rectangle extended up to the top edge."""
    return RectI(
        left=window.left,
        top=min(monitor_top, window.top),
        right=window.right,
        bottom=window.bottom,
    )


def catch_zone(
    island: RectI,
    area_top: int,
    monitor_top: int,
    clear: int,
    catch: int,
) -> RectI:
    """Hot zone while closed.

    At the top edge of the monitor, the edge itself catches the pointer so the
    island rectangle suffices. Below a top desktop panel, extend the hit strip
    from the panel edge down to at least ``catch`` pixels below ``area_top``.
    """
    if area_top <= monitor_top:
        return island
    return RectI(
        left=island.left,
        top=area_top - clear,
        right=island.right,
        bottom=max(island.bottom, area_top + catch),
    )
