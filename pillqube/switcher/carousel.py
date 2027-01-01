"""GTK 3 + Cairo Alt+Tab window carousel overlay with spring scroll and keyboard/Alt-release control."""

from __future__ import annotations

import colorsys
import hashlib
import logging
import math
import time
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango, PangoCairo

import cairo

from pillqube.core.config import Rgba, Theme
from pillqube.core.constants import APP_NAME
from pillqube.panels.base import run_background
from pillqube.switcher import windows as win_mod
from pillqube.switcher.windows import SwitcherWindow
from pillqube.ui_fx import Spring

logger = logging.getLogger(__name__)

# Layout constants (logical px)
OUTER_PAD_X = 24.0
OUTER_PAD_TOP = 20.0
OUTER_PAD_BOTTOM = 16.0
OUTER_RADIUS = 24.0

CARD_W = 136.0
CARD_H = 128.0
CARD_GAP = 10.0
CARD_RADIUS = 16.0
ICON_SIZE_SEL = 60.0
ICON_SIZE_IDLE = 48.0
CLOSE_BTN_R = 10.0
CAPTION_H = 44.0
EMPTY_W = 280.0
EMPTY_H = 88.0

# Animation & safety timings
FRAME_MS = 16
MOD_POLL_MS = 40
GRAB_RETRY_MS = 30
EMPTY_AUTOHIDE_MS = 1100
MOD_GRACE_MS = 80
OMEGA_SCROLL = 24.0


def _set_rgba(cr: cairo.Context, c: Rgba, alpha_override: Optional[float] = None) -> None:
    alpha = (c.a / 255.0) if alpha_override is None else alpha_override
    cr.set_source_rgba(c.r / 255.0, c.g / 255.0, c.b / 255.0, alpha)


def _round_rect(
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


def _monogram_rgb(label: str) -> tuple[float, float, float]:
    digest = hashlib.sha256(label.encode("utf-8", errors="ignore")).digest()
    hue = digest[0] / 255.0
    return colorsys.hsv_to_rgb(hue, 0.52, 0.68)


def _draw_text(
    cr: cairo.Context,
    text: str,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    size: float,
    colour: Rgba,
    weight: int = 400,
    align: str = "center",
    alpha_scale: float = 1.0,
) -> None:
    if not text or w <= 2.0 or h <= 2.0:
        return
    layout = PangoCairo.create_layout(cr)
    desc = Pango.FontDescription()
    desc.set_family("Sans")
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
    layout.set_width(max(1, int(w * Pango.SCALE)))
    p_align = (
        Pango.Alignment.CENTER
        if align == "center"
        else (Pango.Alignment.RIGHT if align == "right" else Pango.Alignment.LEFT)
    )
    layout.set_alignment(p_align)
    _ink, logical = layout.get_pixel_extents()
    ty = y + (h - logical.height) / 2.0
    cr.save()
    _set_rgba(cr, colour, (colour.a / 255.0) * alpha_scale)
    cr.move_to(x, ty)
    PangoCairo.show_layout(cr, layout)
    cr.restore()


def _animations_enabled() -> bool:
    settings = Gtk.Settings.get_default()
    if settings is None:
        return True
    try:
        return bool(settings.get_property("gtk-enable-animations"))
    except Exception:  # noqa: BLE001
        return True


def _active_monitor_rect() -> tuple[int, int, int, int]:
    """Return ``(x, y, w, h)`` for the monitor holding the pointer (or primary)."""
    display = Gdk.Display.get_default()
    if display is None:
        return (0, 0, 1400, 900)
    mon = None
    seat = display.get_default_seat()
    if seat is not None and seat.get_pointer() is not None:
        _scr, px, py = seat.get_pointer().get_position()
        mon = display.get_monitor_at_point(int(px), int(py))
    if mon is None:
        mon = display.get_primary_monitor() or (
            display.get_monitor(0) if display.get_n_monitors() > 0 else None
        )
    if mon is None:
        return (0, 0, 1400, 900)
    geo = mon.get_geometry()
    return (int(geo.x), int(geo.y), int(geo.width), int(geo.height))


def _alt_is_held() -> bool:
    display = Gdk.Display.get_default()
    if display is None:
        return False
    try:
        keymap = Gdk.Keymap.get_for_display(display)
        if keymap is not None:
            return bool(keymap.get_modifier_state() & Gdk.ModifierType.MOD1_MASK)
    except Exception:  # noqa: BLE001
        pass
    return False


class WindowSwitcher:
    """Themed X11 Alt+Tab carousel overlay with MRU ordering and spring sliding."""

    def __init__(self, theme_getter: Optional[Callable[[], Theme]] = None) -> None:
        self._theme_getter = theme_getter
        self._win: Optional[Gtk.Window] = None
        self._canvas: Optional[Gtk.DrawingArea] = None
        self._composited = False

        self._items: list[SwitcherWindow] = []
        self._selected = 0
        self._hover_idx: Optional[int] = None
        self._hover_close_idx: Optional[int] = None
        self._is_open = False
        self._hold_alt = False
        self._opened_at_s = 0.0
        self._grabbed = False
        self._grab_retries = 0
        self._stopped = False

        self._scroll_x = Spring(0.0)
        self._scroll_target_x = 0.0
        self._last_frame_s: Optional[float] = None
        self._anim_timer: Optional[int] = None
        self._mod_timer: Optional[int] = None
        self._grab_timer: Optional[int] = None
        self._empty_timer: Optional[int] = None

        self._win_w = EMPTY_W
        self._win_h = EMPTY_H
        self._view_x = OUTER_PAD_X
        self._view_w = CARD_W

    @property
    def is_open(self) -> bool:
        return self._is_open

    def _theme(self) -> Theme:
        if self._theme_getter is not None:
            try:
                return self._theme_getter()
            except Exception:  # noqa: BLE001
                pass
        return Theme()

    def _ensure_window(self) -> Gtk.Window:
        if self._win is not None:
            return self._win

        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title(f"{APP_NAME} Switcher")
        win.set_role("pillqube-switcher")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.stick()
        win.set_type_hint(Gdk.WindowTypeHint.POPUP_MENU)
        win.set_accept_focus(True)
        win.set_app_paintable(True)

        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        self._composited = bool(visual is not None and screen.is_composited())
        if visual is not None and self._composited:
            win.set_visual(visual)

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
        canvas.connect("motion-notify-event", self._on_motion)
        canvas.connect("button-press-event", self._on_button_press)
        canvas.connect("leave-notify-event", self._on_leave)
        canvas.connect("scroll-event", self._on_scroll)

        win.connect("key-press-event", self._on_key_press)
        win.connect("key-release-event", self._on_key_release)
        win.connect("focus-out-event", self._on_focus_out)
        win.connect("delete-event", lambda _w, _e: (self.cancel(), True)[1])
        win.add(canvas)

        self._win = win
        self._canvas = canvas
        return win

    # --- Public lifecycle ---

    def open_or_cycle(self, *, reverse: bool = False, hold_alt: bool = True) -> None:
        """Open the switcher on first press, or step selection if already visible."""
        if self._stopped:
            return
        if self._is_open:
            self._hold_alt = self._hold_alt or hold_alt
            self.cycle(reverse=reverse)
            return

        items = win_mod.list_windows()
        self._items = items
        self._hold_alt = hold_alt
        self._hover_idx = None
        self._hover_close_idx = None
        self._opened_at_s = time.monotonic()

        if not items:
            self._selected = 0
        elif len(items) == 1:
            self._selected = 0
        elif reverse:
            self._selected = len(items) - 1
        else:
            # Start on the previously focused window (index 1 in MRU order).
            self._selected = 1

        win = self._ensure_window()
        self._is_open = True
        self._update_layout(snap_scroll=True)
        win.show_all()
        win.present_with_time(Gdk.CURRENT_TIME)
        win.grab_focus()
        if self._canvas is not None:
            self._canvas.queue_draw()

        self._grab_retries = 0
        self._try_keyboard_grab()

        if hold_alt:
            self._start_mod_poll()
        if not items:
            self._cancel_empty_timer()
            self._empty_timer = GLib.timeout_add(EMPTY_AUTOHIDE_MS, self._on_empty_timeout)

    def cycle(self, *, reverse: bool = False) -> None:
        if not self._is_open or not self._items:
            return
        step = -1 if reverse else 1
        self._selected = (self._selected + step) % len(self._items)
        self._hover_close_idx = None
        self._update_scroll_target(snap=False)
        if self._canvas is not None:
            self._canvas.queue_draw()

    def commit(self) -> None:
        """Activate the selected window and dismiss the overlay."""
        if not self._is_open:
            return
        chosen = (
            self._items[self._selected]
            if 0 <= self._selected < len(self._items)
            else None
        )
        self._hide_overlay()
        if chosen is not None:
            wid = chosen.wid
            run_background(lambda w=wid: win_mod.activate_window(w))

    def cancel(self) -> None:
        """Dismiss the overlay without switching focus."""
        if not self._is_open:
            return
        self._hide_overlay()

    def shutdown(self) -> None:
        self._stopped = True
        self._hide_overlay()
        if self._win is not None:
            self._win.destroy()
            self._win = None
            self._canvas = None

    def _hide_overlay(self) -> None:
        self._is_open = False
        self._hold_alt = False
        self._hover_idx = None
        self._hover_close_idx = None
        self._stop_anim_timer()
        self._stop_mod_poll()
        self._cancel_grab_timer()
        self._cancel_empty_timer()
        self._release_keyboard_grab()
        if self._win is not None:
            self._win.hide()

    # --- Keyboard grab & Alt-release safety poll ---

    def _try_keyboard_grab(self) -> None:
        if not self._is_open or self._win is None or self._grabbed:
            return
        display = Gdk.Display.get_default()
        gdk_win = self._win.get_window()
        if display is None or gdk_win is None:
            self._schedule_grab_retry()
            return
        seat = display.get_default_seat()
        if seat is None:
            return
        try:
            status = seat.grab(
                gdk_win,
                Gdk.SeatCapabilities.KEYBOARD,
                True,
                None,
                None,
                None,
            )
            if status == Gdk.GrabStatus.SUCCESS:
                self._grabbed = True
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug("switcher keyboard grab failed: %s", exc)
            return
        self._schedule_grab_retry()

    def _schedule_grab_retry(self) -> None:
        if self._grab_retries >= 4 or self._grab_timer is not None:
            return
        self._grab_retries += 1
        self._grab_timer = GLib.timeout_add(GRAB_RETRY_MS, self._on_grab_retry)

    def _on_grab_retry(self) -> bool:
        self._grab_timer = None
        self._try_keyboard_grab()
        return False

    def _cancel_grab_timer(self) -> None:
        if self._grab_timer is not None:
            GLib.source_remove(self._grab_timer)
            self._grab_timer = None

    def _release_keyboard_grab(self) -> None:
        if not self._grabbed:
            return
        self._grabbed = False
        display = Gdk.Display.get_default()
        if display is None:
            return
        seat = display.get_default_seat()
        if seat is not None:
            try:
                seat.ungrab()
            except Exception:  # noqa: BLE001
                pass

    def _start_mod_poll(self) -> None:
        if self._mod_timer is None:
            self._mod_timer = GLib.timeout_add(MOD_POLL_MS, self._on_mod_poll)

    def _stop_mod_poll(self) -> None:
        if self._mod_timer is not None:
            GLib.source_remove(self._mod_timer)
            self._mod_timer = None

    def _on_mod_poll(self) -> bool:
        if not self._is_open or not self._hold_alt:
            self._mod_timer = None
            return False
        elapsed_ms = (time.monotonic() - self._opened_at_s) * 1000.0
        if elapsed_ms >= MOD_GRACE_MS and not _alt_is_held():
            self._mod_timer = None
            self.commit()
            return False
        return True

    def _cancel_empty_timer(self) -> None:
        if self._empty_timer is not None:
            GLib.source_remove(self._empty_timer)
            self._empty_timer = None

    def _on_empty_timeout(self) -> bool:
        self._empty_timer = None
        if self._is_open and not self._items:
            self.cancel()
        return False

    # --- Layout & spring scrolling ---

    def _total_strip_w(self) -> float:
        n = len(self._items)
        if n <= 0:
            return 0.0
        return n * CARD_W + (n - 1) * CARD_GAP

    def _update_layout(self, *, snap_scroll: bool) -> None:
        mx, my, mw, mh = _active_monitor_rect()
        if not self._items:
            self._win_w = EMPTY_W
            self._win_h = EMPTY_H
            self._view_x = OUTER_PAD_X
            self._view_w = EMPTY_W - 2.0 * OUTER_PAD_X
            self._scroll_target_x = 0.0
            self._scroll_x.snap(0.0)
        else:
            max_outer_w = max(CARD_W + 2.0 * OUTER_PAD_X, float(mw) - 64.0)
            strip_w = self._total_strip_w()
            max_cards_w = max_outer_w - 2.0 * OUTER_PAD_X
            visible_w = min(strip_w, max_cards_w)
            self._view_x = OUTER_PAD_X
            self._view_w = visible_w
            self._win_w = visible_w + 2.0 * OUTER_PAD_X
            self._win_h = OUTER_PAD_TOP + CARD_H + CAPTION_H + OUTER_PAD_BOTTOM
            self._update_scroll_target(snap=snap_scroll)

        w_i = max(1, int(round(self._win_w)))
        h_i = max(1, int(round(self._win_h)))
        x_i = mx + (mw - w_i) // 2
        y_i = my + (mh - h_i) // 2
        if self._win is not None:
            self._win.resize(w_i, h_i)
            self._win.move(x_i, y_i)

    def _update_scroll_target(self, *, snap: bool) -> None:
        strip_w = self._total_strip_w()
        max_scroll = max(0.0, strip_w - self._view_w)
        if max_scroll <= 0.5:
            target = 0.0
        else:
            card_cx = self._selected * (CARD_W + CARD_GAP) + CARD_W / 2.0
            target = max(0.0, min(max_scroll, card_cx - self._view_w / 2.0))

        self._scroll_target_x = target
        if snap or not _animations_enabled():
            self._scroll_x.snap(target)
            self._stop_anim_timer()
            return
        self._last_frame_s = time.monotonic()
        if self._anim_timer is None:
            self._anim_timer = GLib.timeout_add(FRAME_MS, self._on_anim_tick)

    def _stop_anim_timer(self) -> None:
        if self._anim_timer is not None:
            GLib.source_remove(self._anim_timer)
            self._anim_timer = None
        self._last_frame_s = None

    def _on_anim_tick(self) -> bool:
        if not self._is_open:
            self._anim_timer = None
            return False
        now = time.monotonic()
        dt = (now - self._last_frame_s) if self._last_frame_s is not None else 0.016
        self._last_frame_s = now
        prev = self._scroll_x.pos
        moving = self._scroll_x.step(self._scroll_target_x, omega=OMEGA_SCROLL, dt=dt)
        if (moving or self._scroll_x.pos != prev) and self._canvas is not None:
            self._canvas.queue_draw()
        if not moving:
            self._anim_timer = None
            return False
        return True

    # --- Geometry hit testing ---

    def _card_rect(self, index: int) -> tuple[float, float, float, float]:
        x = self._view_x + index * (CARD_W + CARD_GAP) - self._scroll_x.pos
        return (x, OUTER_PAD_TOP, CARD_W, CARD_H)

    def _close_center(self, index: int) -> tuple[float, float]:
        cx, cy, cw, _ch = self._card_rect(index)
        return (cx + cw - 15.0, cy + 15.0)

    def _hit_test(self, px: float, py: float) -> tuple[Optional[int], bool]:
        if not self._items:
            return (None, False)
        if px < self._view_x or px > self._view_x + self._view_w:
            return (None, False)
        for idx in range(len(self._items)):
            cx, cy, cw, ch = self._card_rect(idx)
            if cx <= px <= cx + cw and cy <= py <= cy + ch:
                if idx == self._selected or idx == self._hover_idx:
                    bx, by = self._close_center(idx)
                    if math.hypot(px - bx, py - by) <= CLOSE_BTN_R + 2.0:
                        return (idx, True)
                return (idx, False)
        return (None, False)

    # --- Cairo rendering ---

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        if w <= 2.0 or h <= 2.0:
            return False

        theme = self._theme()
        tint = theme.tint
        text_col = theme.text
        subtext = theme.subtext
        accent = theme.accent

        cr.save()
        if self._composited:
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
            _round_rect(cr, 0.5, 0.5, w - 1.0, h - 1.0, OUTER_RADIUS)
            alpha = max(0.84, tint.a / 255.0)
        else:
            cr.rectangle(0.0, 0.0, w, h)
            alpha = 1.0

        cr.set_source_rgba(tint.r / 255.0, tint.g / 255.0, tint.b / 255.0, alpha)
        cr.fill_preserve()

        # Soft top sheen + subtle rim
        sheen = cairo.LinearGradient(0.0, 0.0, 0.0, h * 0.45)
        sheen.add_color_stop_rgba(
            0.0, text_col.r / 255.0, text_col.g / 255.0, text_col.b / 255.0, 0.08
        )
        sheen.add_color_stop_rgba(
            1.0, text_col.r / 255.0, text_col.g / 255.0, text_col.b / 255.0, 0.0
        )
        cr.set_source(sheen)
        cr.fill_preserve()

        _set_rgba(cr, text_col, 0.16)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.restore()

        if not self._items:
            _draw_text(
                cr,
                "No open windows",
                16.0,
                0.0,
                w - 32.0,
                h,
                size=14.0,
                weight=600,
                colour=subtext,
            )
            return False

        # Clip card strip cleanly to view area
        cr.save()
        cr.rectangle(self._view_x - 2.0, OUTER_PAD_TOP - 4.0, self._view_w + 4.0, CARD_H + 8.0)
        cr.clip()

        for idx, item in enumerate(self._items):
            cx, cy, cw, ch = self._card_rect(idx)
            if cx + cw < self._view_x - 12.0 or cx > self._view_x + self._view_w + 12.0:
                continue
            self._draw_card(cr, item, idx, cx, cy, cw, ch, theme)

        cr.restore()

        # Overflow indicators when more windows exist off-screen
        max_scroll = max(0.0, self._total_strip_w() - self._view_w)
        if max_scroll > 0.5:
            mid_y = OUTER_PAD_TOP + CARD_H / 2.0 - 12.0
            if self._scroll_x.pos > 4.0:
                _draw_text(cr, "‹", 4.0, mid_y, 16.0, 24.0, size=20.0, weight=700, colour=subtext)
            if self._scroll_x.pos < max_scroll - 4.0:
                _draw_text(
                    cr, "›", w - 20.0, mid_y, 16.0, 24.0, size=20.0, weight=700, colour=subtext
                )

        # Bottom caption for the selected window
        if 0 <= self._selected < len(self._items):
            sel = self._items[self._selected]
            cap_y = OUTER_PAD_TOP + CARD_H + 6.0
            _draw_text(
                cr,
                sel.title,
                OUTER_PAD_X,
                cap_y,
                w - 2.0 * OUTER_PAD_X,
                20.0,
                size=12.5,
                weight=600,
                colour=text_col,
            )
            hint_text = "Tab next  ·  Shift+Tab prev  ·  Del close  ·  Esc cancel"
            if sel.minimized:
                hint_text = "Minimized  ·  " + hint_text
            _draw_text(
                cr,
                hint_text,
                OUTER_PAD_X,
                cap_y + 20.0,
                w - 2.0 * OUTER_PAD_X,
                16.0,
                size=10.5,
                colour=subtext,
            )
        return False

    def _draw_card(
        self,
        cr: cairo.Context,
        item: SwitcherWindow,
        idx: int,
        x: float,
        y: float,
        w: float,
        h: float,
        theme: Theme,
    ) -> None:
        selected = idx == self._selected
        hovered = idx == self._hover_idx
        text_col = theme.text
        subtext = theme.subtext
        accent = theme.accent
        dim = 0.65 if item.minimized else 1.0

        _round_rect(cr, x, y, w, h, CARD_RADIUS)
        if selected:
            _set_rgba(cr, text_col, 0x22 / 255.0)
            cr.fill_preserve()
            _set_rgba(cr, accent, 0.90)
            cr.set_line_width(1.75)
            cr.stroke()
        elif hovered:
            _set_rgba(cr, text_col, 0x16 / 255.0)
            cr.fill_preserve()
            _set_rgba(cr, text_col, 0.24)
            cr.set_line_width(1.0)
            cr.stroke()
        else:
            _set_rgba(cr, text_col, 0x0C / 255.0)
            cr.fill()

        # Icon (subtle radial accent glow when selected)
        icon_sz = ICON_SIZE_SEL if selected else ICON_SIZE_IDLE
        ix = x + (w - icon_sz) / 2.0
        iy = y + (h - 28.0 - icon_sz) / 2.0 + 4.0

        if selected:
            icx, icy = ix + icon_sz / 2.0, iy + icon_sz / 2.0
            glow = cairo.RadialGradient(icx, icy, icon_sz * 0.12, icx, icy, icon_sz * 0.78)
            glow.add_color_stop_rgba(
                0.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.24
            )
            glow.add_color_stop_rgba(
                1.0, accent.r / 255.0, accent.g / 255.0, accent.b / 255.0, 0.0
            )
            cr.save()
            cr.set_source(glow)
            cr.arc(icx, icy, icon_sz * 0.78, 0.0, math.tau)
            cr.fill()
            cr.restore()

        if item.icon is not None:
            pw, ph = float(item.icon.get_width()), float(item.icon.get_height())
            if pw > 0.0 and ph > 0.0:
                sc = min(icon_sz / pw, icon_sz / ph)
                dw, dh = pw * sc, ph * sc
                cr.save()
                cr.translate(ix + (icon_sz - dw) / 2.0, iy + (icon_sz - dh) / 2.0)
                cr.scale(sc, sc)
                Gdk.cairo_set_source_pixbuf(cr, item.icon, 0.0, 0.0)
                cr.paint_with_alpha(dim)
                cr.restore()
        else:
            r_col, g_col, b_col = _monogram_rgb(item.app_name)
            _round_rect(cr, ix, iy, icon_sz, icon_sz, icon_sz * 0.26)
            cr.set_source_rgba(r_col, g_col, b_col, dim)
            cr.fill()
            glyph = (item.app_name[:1] or "?").upper()
            _draw_text(
                cr,
                glyph,
                ix,
                iy,
                icon_sz,
                icon_sz,
                size=icon_sz * 0.46,
                weight=700,
                colour=Rgba(0xFF, 0xFF, 0xFF, 0xFF),
                alpha_scale=dim,
            )

        # App label inside card
        _draw_text(
            cr,
            item.app_name,
            x + 8.0,
            y + h - 28.0,
            w - 16.0,
            20.0,
            size=11.5,
            weight=700 if selected else 500,
            colour=text_col if selected else subtext,
            alpha_scale=dim,
        )

        # Close button on selected or hovered card
        if selected or hovered:
            bx, by = self._close_center(idx)
            hov_close = self._hover_close_idx == idx
            cr.new_sub_path()
            cr.arc(bx, by, CLOSE_BTN_R, 0.0, math.tau)
            if hov_close:
                cr.set_source_rgba(1.0, 0.27, 0.23, 0.85)
            else:
                _set_rgba(cr, text_col, 0.16)
            cr.fill()
            _draw_text(
                cr,
                "×",
                bx - CLOSE_BTN_R,
                by - CLOSE_BTN_R - 0.5,
                CLOSE_BTN_R * 2.0,
                CLOSE_BTN_R * 2.0,
                size=13.0,
                weight=700,
                colour=Rgba(0xFF, 0xFF, 0xFF, 0xFF) if hov_close else text_col,
            )

    # --- Closing a window directly from the carousel ---

    def _close_item_at(self, idx: int) -> None:
        if not (0 <= idx < len(self._items)):
            return
        removed = self._items.pop(idx)
        wid = removed.wid
        run_background(lambda w=wid: win_mod.close_window(w))
        if not self._items:
            self.cancel()
            return
        if self._selected >= len(self._items):
            self._selected = len(self._items) - 1
        elif idx < self._selected:
            self._selected -= 1
        self._hover_idx = None
        self._hover_close_idx = None
        self._update_layout(snap_scroll=False)
        if self._canvas is not None:
            self._canvas.queue_draw()

    # --- Input callbacks ---

    def _on_key_press(self, _w: Gtk.Widget, ev: Gdk.EventKey) -> bool:
        kv = ev.keyval
        shift = bool(ev.state & Gdk.ModifierType.SHIFT_MASK)

        if kv == Gdk.KEY_Escape:
            self.cancel()
            return True
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            self.commit()
            return True
        if kv == Gdk.KEY_ISO_Left_Tab:
            self.cycle(reverse=True)
            return True
        if kv == Gdk.KEY_Tab:
            self.cycle(reverse=shift)
            return True
        if kv in (Gdk.KEY_Right, Gdk.KEY_Down):
            self.cycle(reverse=False)
            return True
        if kv in (Gdk.KEY_Left, Gdk.KEY_Up):
            self.cycle(reverse=True)
            return True
        if kv == Gdk.KEY_Home and self._items:
            self._selected = 0
            self._update_scroll_target(snap=False)
            if self._canvas is not None:
                self._canvas.queue_draw()
            return True
        if kv == Gdk.KEY_End and self._items:
            self._selected = len(self._items) - 1
            self._update_scroll_target(snap=False)
            if self._canvas is not None:
                self._canvas.queue_draw()
            return True
        if kv in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            self._close_item_at(self._selected)
            return True
        return False

    def _on_key_release(self, _w: Gtk.Widget, ev: Gdk.EventKey) -> bool:
        if self._hold_alt and ev.keyval in (
            Gdk.KEY_Alt_L,
            Gdk.KEY_Alt_R,
            Gdk.KEY_Meta_L,
            Gdk.KEY_Meta_R,
        ):
            self.commit()
            return True
        return False

    def _on_focus_out(self, _w: Gtk.Widget, _ev: Gdk.EventFocus) -> bool:
        if self._is_open and not self._grabbed:
            self.cancel()
        return False

    def _on_motion(self, widget: Gtk.DrawingArea, ev: Gdk.EventMotion) -> bool:
        hit_idx, on_close = self._hit_test(ev.x, ev.y)
        new_close = hit_idx if on_close else None
        changed = (hit_idx != self._hover_idx) or (new_close != self._hover_close_idx)
        self._hover_idx = hit_idx
        self._hover_close_idx = new_close
        if changed:
            widget.queue_draw()
        return False

    def _on_button_press(self, _w: Gtk.DrawingArea, ev: Gdk.EventButton) -> bool:
        if ev.button == 3:
            self.cancel()
            return True
        if ev.button != 1:
            return False
        if not self._items:
            self.cancel()
            return True
        hit_idx, on_close = self._hit_test(ev.x, ev.y)
        if hit_idx is None:
            return False
        if on_close:
            self._close_item_at(hit_idx)
            return True
        self._selected = hit_idx
        self.commit()
        return True

    def _on_leave(self, widget: Gtk.DrawingArea, _ev: Gdk.EventCrossing) -> bool:
        if self._hover_idx is not None or self._hover_close_idx is not None:
            self._hover_idx = None
            self._hover_close_idx = None
            widget.queue_draw()
        return False

    def _on_scroll(self, _w: Gtk.DrawingArea, ev: Gdk.EventScroll) -> bool:
        if not self._items:
            return False
        if ev.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            self.cycle(reverse=True)
            return True
        if ev.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            self.cycle(reverse=False)
            return True
        if ev.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = ev.get_scroll_deltas()
            if ok:
                primary = dx if abs(dx) > abs(dy) else dy
                if abs(primary) >= 0.25:
                    self.cycle(reverse=(primary < 0.0))
                    return True
        return False
