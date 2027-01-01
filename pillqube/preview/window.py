"""Floating GTK 3 Quick File Preview window with zoom, PDF paging, text wrap, and Nemo action."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import re
import sys
import threading
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

import cairo

from pillqube.core.config import Rgba, Theme
from pillqube.core.constants import APP_NAME
from pillqube.preview import content as content_mod
from pillqube.preview.content import PreviewInfo, PreviewKind

logger = logging.getLogger(__name__)

DEFAULT_W = 760
DEFAULT_H = 540
MIN_W = 420
MIN_H = 300
CORNER_RADIUS = 16.0
ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
ZOOM_STEP = 1.25
_EXEC_SPECIAL_RE = re.compile(r'([ \t\n"\'\\><~|&;$*?#()`])')

_active_window: Optional[PreviewWindow] = None


def _load_theme_fallback() -> Theme:
    try:
        from pillqube.core import config as config_mod
        from pillqube.core.constants import CONFIG_FILE

        text = CONFIG_FILE.read_text(encoding="utf-8")
        return config_mod.parse(text).active_theme()
    except Exception:  # noqa: BLE001
        return Theme()


def _exec_quote(arg: str) -> str:
    if not arg:
        return '""'
    if not _EXEC_SPECIAL_RE.search(arg):
        return arg
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _round_rect(
    cr: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    r: float,
) -> None:
    rad = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - rad, y + rad, rad, -math.pi / 2.0, 0.0)
    cr.arc(x + w - rad, y + h - rad, rad, 0.0, math.pi / 2.0)
    cr.arc(x + rad, y + h - rad, rad, math.pi / 2.0, math.pi)
    cr.arc(x + rad, y + rad, rad, math.pi, 1.5 * math.pi)
    cr.close_path()


# --- Optional Nemo right-click action ---


def nemo_action_path() -> Path:
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(raw) if (raw and os.path.isabs(raw)) else (Path.home() / ".local" / "share")
    return base / "nemo" / "actions" / "pillqube-preview.nemo_action"


def nemo_action_installed() -> bool:
    return nemo_action_path().is_file()


def install_nemo_action() -> bool:
    """Install a Nemo right-click menu entry invoking Pillqube's Quick Preview."""
    script_path = Path(__file__).resolve().parent.parent / "main.py"
    python_bin = sys.executable or "python3"
    exec_line = f"{_exec_quote(python_bin)} {_exec_quote(str(script_path))} --preview %F"
    content = (
        "[Nemo Action]\n"
        f"Name=Quick Preview ({APP_NAME})\n"
        f"Comment=Preview this file in {APP_NAME}\n"
        f"Exec={exec_line}\n"
        "Icon-Name=document-print-preview-symbolic\n"
        "Selection=any\n"
        "Extensions=any;\n"
        "Quote=double\n"
    )
    target = nemo_action_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return True
    except OSError as exc:
        logger.debug("could not write Nemo action %s: %s", target, exc)
        return False


def remove_nemo_action() -> bool:
    try:
        nemo_action_path().unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.debug("could not remove Nemo action: %s", exc)
        return False


# --- Floating preview window ---


class PreviewWindow:
    """Themed floating preview window for images, GIFs, PDFs, text/code, and metadata."""

    def __init__(
        self,
        paths: list[Path],
        index: int = 0,
        *,
        theme: Optional[Theme] = None,
        standalone: bool = False,
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        self._paths = list(paths)
        self._index = max(0, min(index, max(0, len(self._paths) - 1)))
        self._theme = theme if theme is not None else _load_theme_fallback()
        self._standalone = standalone
        self._on_close = on_close

        self._load_gen = 0
        self._pdf_gen = 0
        self._info: Optional[PreviewInfo] = None
        self._poppler_doc: Optional[object] = None
        self._pdf_page_index = 0
        self._pdf_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._zoom = 1.0  # 1.0 = fit-to-window for images/PDFs
        self._fit_mode = True
        self._wrap = True
        self._closed = False

        self._css_provider = Gtk.CssProvider()
        self._build_window()
        self._load_current()

    def _build_window(self) -> None:
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title(f"{APP_NAME} Preview")
        win.set_decorated(False)
        win.set_resizable(True)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        win.set_position(Gtk.WindowPosition.CENTER)
        win.set_app_paintable(True)
        win.set_default_size(DEFAULT_W, DEFAULT_H)
        win.set_size_request(MIN_W, MIN_H)

        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        self._composited = bool(visual is not None and screen.is_composited())
        if visual is not None and self._composited:
            win.set_visual(visual)

        Gtk.StyleContext.add_provider_for_screen(
            screen,
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 3,
        )
        self._apply_css()

        win.connect("draw", self._on_window_draw)
        win.connect("key-press-event", self._on_key_press)
        win.connect("destroy", self._on_destroyed)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        root.set_margin_start(12)
        root.set_margin_end(12)
        root.set_margin_top(10)
        root.set_margin_bottom(10)

        # Draggable header bar
        header_ev = Gtk.EventBox()
        header_ev.set_visible_window(False)
        header_ev.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        header_ev.connect("button-press-event", self._on_header_drag)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._hdr_icon = Gtk.Image.new_from_icon_name("text-x-generic-symbolic", Gtk.IconSize.MENU)
        self._hdr_icon.set_pixel_size(18)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._hdr_title = Gtk.Label()
        self._hdr_title.get_style_context().add_class("pq-prv-title")
        self._hdr_title.set_xalign(0.0)
        self._hdr_title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self._hdr_sub = Gtk.Label()
        self._hdr_sub.get_style_context().add_class("pq-prv-sub")
        self._hdr_sub.set_xalign(0.0)
        self._hdr_sub.set_ellipsize(Pango.EllipsizeMode.END)
        title_col.pack_start(self._hdr_title, False, False, 0)
        title_col.pack_start(self._hdr_sub, False, False, 0)

        # Contextual toolbar buttons
        self._zoom_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._zoom_box.set_no_show_all(True)
        z_out = self._make_icon_btn("zoom-out-symbolic", "Zoom out (-)", lambda: self._step_zoom(1.0 / ZOOM_STEP))
        self._zoom_reset_btn = Gtk.Button(label="Fit")
        self._zoom_reset_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._zoom_reset_btn.set_focus_on_click(False)
        self._zoom_reset_btn.get_style_context().add_class("pq-prv-chip")
        self._zoom_reset_btn.connect("clicked", lambda _b: self._reset_zoom())
        z_in = self._make_icon_btn("zoom-in-symbolic", "Zoom in (+)", lambda: self._step_zoom(ZOOM_STEP))
        self._zoom_box.pack_start(z_out, False, False, 0)
        self._zoom_box.pack_start(self._zoom_reset_btn, False, False, 0)
        self._zoom_box.pack_start(z_in, False, False, 0)
        for child in self._zoom_box.get_children():
            child.show()

        self._pdf_nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._pdf_nav_box.set_no_show_all(True)
        p_prev = self._make_icon_btn("go-previous-symbolic", "Previous page", lambda: self._step_pdf(-1))
        self._pdf_page_lbl = Gtk.Label()
        self._pdf_page_lbl.get_style_context().add_class("pq-prv-sub")
        p_next = self._make_icon_btn("go-next-symbolic", "Next page", lambda: self._step_pdf(1))
        self._pdf_nav_box.pack_start(p_prev, False, False, 0)
        self._pdf_nav_box.pack_start(self._pdf_page_lbl, False, False, 4)
        self._pdf_nav_box.pack_start(p_next, False, False, 0)
        for child in self._pdf_nav_box.get_children():
            child.show()

        self._wrap_btn = self._make_icon_btn(
            "format-justify-left-symbolic", "Toggle word wrap (W)", self._toggle_wrap
        )
        self._wrap_btn.set_no_show_all(True)

        copy_btn = self._make_icon_btn("edit-copy-symbolic", "Copy file path", self._copy_path)
        folder_btn = self._make_icon_btn("folder-open-symbolic", "Show in folder (Ctrl+Enter)", self._reveal_file)
        open_btn = self._make_icon_btn("document-open-symbolic", "Open (Enter)", self._open_file)
        close_btn = self._make_icon_btn("window-close-symbolic", "Close (Esc / Space)", self.close)

        header.pack_start(self._hdr_icon, False, False, 0)
        header.pack_start(title_col, True, True, 0)
        header.pack_end(close_btn, False, False, 0)
        header.pack_end(open_btn, False, False, 0)
        header.pack_end(folder_btn, False, False, 0)
        header.pack_end(copy_btn, False, False, 0)
        header.pack_end(self._wrap_btn, False, False, 0)
        header.pack_end(self._pdf_nav_box, False, False, 4)
        header.pack_end(self._zoom_box, False, False, 4)
        header_ev.add(header)

        # Body stack
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(100)
        self._stack.set_vexpand(True)

        # 1. Loading
        load_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        load_box.set_valign(Gtk.Align.CENTER)
        load_box.set_halign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.start()
        load_lbl = Gtk.Label(label="Loading preview…")
        load_lbl.get_style_context().add_class("pq-prv-sub")
        load_box.pack_start(spinner, False, False, 0)
        load_box.pack_start(load_lbl, False, False, 0)
        self._stack.add_named(load_box, "loading")

        # 2. Static image / Poppler PDF canvas
        self._canvas_scroll = Gtk.ScrolledWindow()
        self._canvas_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._canvas_scroll.set_overlay_scrolling(True)
        self._canvas_scroll.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self._canvas_scroll.connect("scroll-event", self._on_canvas_scroll)
        self._canvas = Gtk.DrawingArea()
        self._canvas.connect("draw", self._on_draw_canvas)
        self._canvas_scroll.add(self._canvas)
        self._stack.add_named(self._canvas_scroll, "canvas")

        # 3. Animated GIF view
        self._gif_image = Gtk.Image()
        self._gif_image.set_halign(Gtk.Align.CENTER)
        self._gif_image.set_valign(Gtk.Align.CENTER)
        self._stack.add_named(self._gif_image, "gif")

        # 4. Text / code view
        self._text_view = Gtk.TextView()
        self._text_view.set_editable(False)
        self._text_view.set_cursor_visible(False)
        self._text_view.set_monospace(True)
        self._text_view.set_left_margin(12)
        self._text_view.set_right_margin(12)
        self._text_view.set_top_margin(10)
        self._text_view.set_bottom_margin(10)
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._text_view.get_style_context().add_class("pq-prv-text")
        text_scroll = Gtk.ScrolledWindow()
        text_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        text_scroll.set_overlay_scrolling(True)
        text_scroll.add(self._text_view)
        self._stack.add_named(text_scroll, "text")

        # 5. Summary / folder / media / missing info view
        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info_box.set_valign(Gtk.Align.CENTER)
        info_box.set_halign(Gtk.Align.CENTER)
        self._info_icon = Gtk.Image()
        self._info_icon.set_pixel_size(64)
        self._info_name = Gtk.Label()
        self._info_name.get_style_context().add_class("pq-prv-big")
        self._info_name.set_line_wrap(True)
        self._info_name.set_justify(Gtk.Justification.CENTER)
        self._info_detail = Gtk.Label()
        self._info_detail.get_style_context().add_class("pq-prv-sub")
        self._info_detail.set_justify(Gtk.Justification.CENTER)
        self._info_path = Gtk.Label()
        self._info_path.get_style_context().add_class("pq-prv-sub")
        self._info_path.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self._info_path.set_max_width_chars(56)
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.CENTER)
        btn_row.set_margin_top(6)
        open_act = Gtk.Button(label="Open")
        open_act.set_relief(Gtk.ReliefStyle.NONE)
        open_act.set_focus_on_click(False)
        open_act.get_style_context().add_class("pq-prv-primary")
        open_act.connect("clicked", lambda _b: self._open_file())
        reveal_act = Gtk.Button(label="Show in folder")
        reveal_act.set_relief(Gtk.ReliefStyle.NONE)
        reveal_act.set_focus_on_click(False)
        reveal_act.get_style_context().add_class("pq-prv-chip")
        reveal_act.connect("clicked", lambda _b: self._reveal_file())
        btn_row.pack_start(open_act, False, False, 0)
        btn_row.pack_start(reveal_act, False, False, 0)
        info_box.pack_start(self._info_icon, False, False, 0)
        info_box.pack_start(self._info_name, False, False, 0)
        info_box.pack_start(self._info_detail, False, False, 0)
        info_box.pack_start(self._info_path, False, False, 0)
        info_box.pack_start(btn_row, False, False, 0)
        self._stack.add_named(info_box, "info")

        # Sibling footer bar (hidden when previewing a single file)
        self._footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._footer.set_no_show_all(True)
        self._sib_prev = self._make_icon_btn("go-previous-symbolic", "Previous file", lambda: self._step_sibling(-1))
        self._sib_lbl = Gtk.Label()
        self._sib_lbl.get_style_context().add_class("pq-prv-sub")
        self._sib_lbl.set_hexpand(True)
        self._sib_lbl.set_halign(Gtk.Align.CENTER)
        self._sib_next = self._make_icon_btn("go-next-symbolic", "Next file", lambda: self._step_sibling(1))
        self._footer.pack_start(self._sib_prev, False, False, 0)
        self._footer.pack_start(self._sib_lbl, True, True, 0)
        self._footer.pack_end(self._sib_next, False, False, 0)
        for child in self._footer.get_children():
            child.show()

        root.pack_start(header_ev, False, False, 0)
        root.pack_start(self._stack, True, True, 0)
        root.pack_start(self._footer, False, False, 0)

        win.add(root)
        win.show_all()
        self._sync_footer()
        self._win = win

    def _make_icon_btn(
        self,
        icon_name: str,
        tooltip: str,
        on_click: Callable[[], None],
    ) -> Gtk.Button:
        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_focus_on_click(False)
        btn.set_tooltip_text(tooltip)
        btn.get_style_context().add_class("pq-prv-icon-btn")
        btn.set_image(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU))
        btn.connect("clicked", lambda _b: on_click())
        return btn

    def _apply_css(self) -> None:
        t = self._theme
        hover = Rgba(t.text.r, t.text.g, t.text.b, 0x1A)
        chip = Rgba(t.text.r, t.text.g, t.text.b, 0x14)
        text_bg = Rgba(t.tint.r, t.tint.g, t.tint.b, 0x40)
        lum = 0.299 * t.accent.r + 0.587 * t.accent.g + 0.114 * t.accent.b
        accent_ink = "#101012" if lum > 140.0 else "#FFFFFF"

        css = f"""
        window {{
            background-color: transparent;
        }}
        .pq-prv-title {{
            color: {t.text.to_css()};
            font-size: 13.5px;
            font-weight: 700;
        }}
        .pq-prv-big {{
            color: {t.text.to_css()};
            font-size: 16px;
            font-weight: 700;
        }}
        .pq-prv-sub {{
            color: {t.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-prv-icon-btn {{
            background-image: none;
            background-color: transparent;
            color: {t.text.to_css()};
            border: none;
            border-radius: 8px;
            min-width: 26px;
            min-height: 26px;
            padding: 0;
        }}
        .pq-prv-icon-btn:hover {{
            background-color: {hover.to_css()};
        }}
        .pq-prv-chip {{
            background-image: none;
            background-color: {chip.to_css()};
            color: {t.text.to_css()};
            border: none;
            border-radius: 9px;
            padding: 2px 9px;
            font-size: 11px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-prv-chip:hover {{
            background-color: {hover.to_css()};
        }}
        .pq-prv-primary {{
            background-image: none;
            background-color: {t.accent.to_css()};
            color: {accent_ink};
            border: none;
            border-radius: 9px;
            padding: 3px 14px;
            font-size: 11.5px;
            font-weight: 700;
            min-height: 26px;
        }}
        .pq-prv-text,
        .pq-prv-text text {{
            background-color: {text_bg.to_css()};
            color: {t.text.to_css()};
            font-size: 12px;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("preview CSS load failed: %s", exc)

    # --- Public controls ---

    def show_paths(self, paths: list[Path], index: int = 0) -> None:
        self._paths = list(paths)
        self._index = max(0, min(index, max(0, len(self._paths) - 1)))
        self._sync_footer()
        self._load_current()
        self._win.present()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._win.destroy()

    def _on_destroyed(self, _widget: Gtk.Widget) -> None:
        global _active_window
        self._closed = True
        self._load_gen += 1
        self._pdf_gen += 1
        self._info = None
        self._poppler_doc = None
        self._pdf_pixbuf = None
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
        if _active_window is self:
            _active_window = None
        if self._on_close is not None:
            self._on_close()
        if self._standalone:
            Gtk.main_quit()

    # --- Loading & rendering ---

    def _current_path(self) -> Optional[Path]:
        if 0 <= self._index < len(self._paths):
            return self._paths[self._index]
        return None

    def _sync_footer(self) -> None:
        multi = len(self._paths) > 1
        self._footer.set_visible(multi)
        if multi:
            self._sib_lbl.set_text(f"{self._index + 1} / {len(self._paths)}")
            self._sib_prev.set_sensitive(self._index > 0)
            self._sib_next.set_sensitive(self._index < len(self._paths) - 1)

    def _load_current(self) -> None:
        target = self._current_path()
        if target is None:
            self.close()
            return
        self._load_gen += 1
        self._pdf_gen += 1
        gen = self._load_gen

        self._info = None
        self._poppler_doc = None
        self._pdf_pixbuf = None
        self._pdf_page_index = 0
        self._zoom = 1.0
        self._fit_mode = True
        self._zoom_box.hide()
        self._pdf_nav_box.hide()
        self._wrap_btn.hide()
        self._zoom_reset_btn.set_label("Fit")

        self._hdr_title.set_text(target.name or str(target))
        self._hdr_sub.set_text("Loading…")
        self._stack.set_visible_child_name("loading")

        def _worker() -> None:
            info = content_mod.load_preview(target)
            GLib.idle_add(lambda g=gen, res=info: (self._apply_info(g, res), False)[1])

        threading.Thread(target=_worker, name="pillqube-preview", daemon=True).start()

    def _apply_info(self, gen: int, info: PreviewInfo) -> None:
        if self._closed or gen != self._load_gen:
            return
        self._info = info
        self._hdr_icon.set_from_icon_name(info.icon_name, Gtk.IconSize.MENU)
        self._hdr_title.set_text(info.name)
        self._hdr_sub.set_text(
            f"{info.parent_display} · {info.subtitle}" if info.subtitle else info.parent_display
        )

        if info.kind is PreviewKind.IMAGE and info.pixbuf is not None:
            self._zoom_box.show()
            self._update_canvas_size()
            self._stack.set_visible_child_name("canvas")
            self._canvas.queue_draw()
            return

        if info.kind is PreviewKind.GIF and info.animation is not None:
            self._gif_image.set_from_animation(info.animation)
            self._stack.set_visible_child_name("gif")
            return

        if info.kind is PreviewKind.PDF:
            if info.pdf_backend == "poppler":
                doc, err = content_mod.open_poppler_document(info.path)
                if doc is not None:
                    self._poppler_doc = doc
                    try:
                        info.pdf_pages = int(doc.get_n_pages())  # type: ignore[attr-defined]
                    except Exception:  # noqa: BLE001
                        info.pdf_pages = 0
                    if info.pdf_pages > 0:
                        self._zoom_box.show()
                        self._pdf_nav_box.show()
                        self._sync_pdf_label()
                        self._update_canvas_size()
                        self._stack.set_visible_child_name("canvas")
                        self._canvas.queue_draw()
                        return
                info.error = err or "Empty or unreadable PDF"
                info.kind = PreviewKind.FILE
            elif info.pdf_backend == "pdftoppm" and info.pdf_pages > 0:
                self._zoom_box.show()
                self._pdf_nav_box.show()
                self._sync_pdf_label()
                self._stack.set_visible_child_name("loading")
                self._render_pdf_fallback_page()
                return

        if info.kind is PreviewKind.TEXT:
            buf = self._text_view.get_buffer()
            buf.set_text(info.text)
            buf.place_cursor(buf.get_start_iter())
            self._wrap_btn.show()
            self._stack.set_visible_child_name("text")
            return

        # Folder / Media / Generic / Missing
        self._info_icon.set_from_icon_name(info.icon_name, Gtk.IconSize.DIALOG)
        self._info_name.set_text(info.name)
        lines = [info.mime_desc]
        if info.subtitle:
            lines.append(info.subtitle)
        if info.modified_str:
            lines.append(f"Modified {info.modified_str}")
        if info.error:
            lines.append(info.error)
        self._info_detail.set_text(" · ".join(x for x in lines if x))
        self._info_path.set_text(str(info.path))
        self._stack.set_visible_child_name("info")

    def _sync_pdf_label(self) -> None:
        total = self._info.pdf_pages if self._info is not None else 0
        self._pdf_page_lbl.set_text(f"{self._pdf_page_index + 1} / {max(1, total)}")

    def _render_pdf_fallback_page(self) -> None:
        info = self._info
        if info is None or info.pdf_backend != "pdftoppm":
            return
        self._pdf_gen += 1
        p_gen = self._pdf_gen
        dpi = int(round(130 * self._zoom)) if not self._fit_mode else 130
        target_path = info.path
        page_idx = self._pdf_page_index

        def _worker() -> None:
            pb = content_mod.render_pdf_page_pdftoppm(target_path, page_idx, dpi=dpi)
            GLib.idle_add(lambda g=p_gen, res=pb: (self._apply_pdf_pixbuf(g, res), False)[1])

        threading.Thread(target=_worker, name="pillqube-pdf", daemon=True).start()

    def _apply_pdf_pixbuf(self, p_gen: int, pb: Optional[GdkPixbuf.Pixbuf]) -> None:
        if self._closed or p_gen != self._pdf_gen:
            return
        if pb is None:
            if self._info is not None:
                self._info.error = "Could not render PDF page"
            self._stack.set_visible_child_name("info")
            return
        self._pdf_pixbuf = pb
        self._update_canvas_size()
        self._stack.set_visible_child_name("canvas")
        self._canvas.queue_draw()

    def _natural_content_size(self) -> tuple[float, float]:
        info = self._info
        if info is None:
            return (0.0, 0.0)
        if info.kind is PreviewKind.IMAGE and info.pixbuf is not None:
            return (float(info.pixbuf.get_width()), float(info.pixbuf.get_height()))
        if info.kind is PreviewKind.PDF:
            if self._poppler_doc is not None and info.pdf_pages > 0:
                try:
                    page = self._poppler_doc.get_page(self._pdf_page_index)  # type: ignore[attr-defined]
                    pw, ph = page.get_size()
                    return (float(pw), float(ph))
                except Exception:  # noqa: BLE001
                    return (0.0, 0.0)
            if self._pdf_pixbuf is not None:
                return (float(self._pdf_pixbuf.get_width()), float(self._pdf_pixbuf.get_height()))
        return (0.0, 0.0)

    def _update_canvas_size(self) -> None:
        if self._fit_mode:
            self._canvas.set_size_request(-1, -1)
            return
        nat_w, nat_h = self._natural_content_size()
        if nat_w > 0.0 and nat_h > 0.0:
            self._canvas.set_size_request(
                max(1, int(round(nat_w * self._zoom))),
                max(1, int(round(nat_h * self._zoom))),
            )

    def _on_window_draw(self, widget: Gtk.Widget, cr: cairo.Context) -> bool:
        w = float(widget.get_allocated_width())
        h = float(widget.get_allocated_height())
        t = self._theme
        cr.save()
        if self._composited:
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
            _round_rect(cr, 0.5, 0.5, w - 1.0, h - 1.0, CORNER_RADIUS)
            alpha = max(0.88, t.tint.a / 255.0)
        else:
            cr.rectangle(0.0, 0.0, w, h)
            alpha = 1.0
        cr.set_source_rgba(t.tint.r / 255.0, t.tint.g / 255.0, t.tint.b / 255.0, alpha)
        cr.fill_preserve()
        cr.set_source_rgba(t.text.r / 255.0, t.text.g / 255.0, t.text.b / 255.0, 0.16)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.restore()
        return False

    def _on_draw_canvas(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        info = self._info
        if info is None:
            return False
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        nat_w, nat_h = self._natural_content_size()
        if aw <= 1.0 or ah <= 1.0 or nat_w <= 0.0 or nat_h <= 0.0:
            return False

        if self._fit_mode:
            scale = min(aw / nat_w, ah / nat_h)
            if info.kind is PreviewKind.IMAGE:
                scale = min(scale, 1.0) if (nat_w <= 64.0 and nat_h <= 64.0) else scale
        else:
            scale = self._zoom

        dw, dh = nat_w * scale, nat_h * scale
        ox = (aw - dw) / 2.0
        oy = (ah - dh) / 2.0

        if info.kind is PreviewKind.PDF and self._poppler_doc is not None:
            try:
                page = self._poppler_doc.get_page(self._pdf_page_index)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                return False
            cr.save()
            cr.rectangle(ox, oy, dw, dh)
            cr.set_source_rgb(1.0, 1.0, 1.0)
            cr.fill()
            cr.translate(ox, oy)
            cr.scale(scale, scale)
            page.render(cr)
            cr.restore()
            return False

        pb = info.pixbuf if info.kind is PreviewKind.IMAGE else self._pdf_pixbuf
        if pb is not None:
            cr.save()
            cr.translate(ox, oy)
            cr.scale(scale, scale)
            Gdk.cairo_set_source_pixbuf(cr, pb, 0.0, 0.0)
            cr.paint()
            cr.restore()
        return False

    # --- Actions & events ---

    def _step_zoom(self, factor: float) -> None:
        if self._info is None or self._info.kind not in (PreviewKind.IMAGE, PreviewKind.PDF):
            return
        if self._fit_mode:
            aw = float(self._canvas_scroll.get_allocated_width())
            ah = float(self._canvas_scroll.get_allocated_height())
            nat_w, nat_h = self._natural_content_size()
            base = min(aw / nat_w, ah / nat_h) if (nat_w > 0 and nat_h > 0 and aw > 1 and ah > 1) else 1.0
            self._zoom = max(ZOOM_MIN, min(ZOOM_MAX, base * factor))
            self._fit_mode = False
        else:
            self._zoom = max(ZOOM_MIN, min(ZOOM_MAX, self._zoom * factor))
        self._zoom_reset_btn.set_label(f"{round(self._zoom * 100)}%")
        self._update_canvas_size()
        self._canvas.queue_draw()

    def _reset_zoom(self) -> None:
        self._fit_mode = True
        self._zoom = 1.0
        self._zoom_reset_btn.set_label("Fit")
        self._update_canvas_size()
        self._canvas.queue_draw()

    def _step_pdf(self, delta: int) -> None:
        info = self._info
        if info is None or info.kind is not PreviewKind.PDF or info.pdf_pages <= 1:
            return
        nxt = max(0, min(info.pdf_pages - 1, self._pdf_page_index + delta))
        if nxt == self._pdf_page_index:
            return
        self._pdf_page_index = nxt
        self._sync_pdf_label()
        if info.pdf_backend == "pdftoppm":
            self._render_pdf_fallback_page()
        else:
            self._update_canvas_size()
            self._canvas.queue_draw()

    def _step_sibling(self, delta: int) -> None:
        if len(self._paths) <= 1:
            return
        nxt = max(0, min(len(self._paths) - 1, self._index + delta))
        if nxt == self._index:
            return
        self._index = nxt
        self._sync_footer()
        self._load_current()

    def _toggle_wrap(self) -> None:
        self._wrap = not self._wrap
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR if self._wrap else Gtk.WrapMode.NONE)

    def _copy_path(self) -> None:
        target = self._current_path()
        if target is None:
            return
        clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        if clip is not None:
            clip.set_text(str(target), -1)
            clip.store()

    def _open_file(self) -> None:
        target = self._current_path()
        if target is not None and content_mod.open_default(target):
            self.close()

    def _reveal_file(self) -> None:
        target = self._current_path()
        if target is not None:
            content_mod.reveal_in_file_manager(target)

    def _on_header_drag(self, _w: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 1:
            self._win.begin_move_drag(1, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _on_canvas_scroll(self, _w: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        if not (event.state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if event.direction == Gdk.ScrollDirection.UP:
            self._step_zoom(ZOOM_STEP)
            return True
        if event.direction == Gdk.ScrollDirection.DOWN:
            self._step_zoom(1.0 / ZOOM_STEP)
            return True
        if event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if ok and abs(dy) > 0.05:
                self._step_zoom(ZOOM_STEP if dy < 0 else (1.0 / ZOOM_STEP))
                return True
        return False

    def _on_key_press(self, _w: Gtk.Widget, event: Gdk.EventKey) -> bool:
        kv = event.keyval
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if kv in (Gdk.KEY_Escape, Gdk.KEY_space):
            self.close()
            return True
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if ctrl:
                self._reveal_file()
            else:
                self._open_file()
            return True
        if kv in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self._step_zoom(ZOOM_STEP)
            return True
        if kv in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._step_zoom(1.0 / ZOOM_STEP)
            return True
        if kv in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self._reset_zoom()
            return True
        if kv in (Gdk.KEY_w, Gdk.KEY_W) and self._info is not None and self._info.kind is PreviewKind.TEXT:
            self._toggle_wrap()
            return True
        is_pdf = self._info is not None and self._info.kind is PreviewKind.PDF
        if kv in (Gdk.KEY_Left, Gdk.KEY_Page_Up):
            if is_pdf and not ctrl:
                self._step_pdf(-1)
            else:
                self._step_sibling(-1)
            return True
        if kv in (Gdk.KEY_Right, Gdk.KEY_Page_Down):
            if is_pdf and not ctrl:
                self._step_pdf(1)
            else:
                self._step_sibling(1)
            return True
        return False


# --- Singleton API ---


def preview_file(
    path: str | Path,
    *,
    siblings: Optional[list[str | Path]] = None,
    theme: Optional[Theme] = None,
    on_close: Optional[Callable[[], None]] = None,
) -> Optional[PreviewWindow]:
    """Open (or reuse) Pillqube's floating Quick File Preview window."""
    global _active_window
    main_path = content_mod.sanitize_path(path)
    if main_path is None:
        return None
    all_paths: list[Path] = []
    if siblings:
        for item in siblings:
            san = content_mod.sanitize_path(item)
            if san is not None:
                all_paths.append(san)
    if main_path not in all_paths:
        all_paths = [main_path, *all_paths]
    idx = all_paths.index(main_path)

    if _active_window is not None and not _active_window._closed:
        _active_window.show_paths(all_paths, idx)
        return _active_window

    _active_window = PreviewWindow(
        all_paths, idx, theme=theme, standalone=False, on_close=on_close
    )
    return _active_window


def close_preview() -> None:
    if _active_window is not None:
        _active_window.close()


def main_cli(raw_paths: list[str]) -> int:
    valid: list[Path] = []
    for raw in raw_paths:
        san = content_mod.sanitize_path(raw)
        if san is not None:
            valid.append(san)
    if not valid:
        print("Usage: python3 -m pillqube.preview.window <file> [more files...]", file=sys.stderr)
        return 2
    PreviewWindow(valid, 0, standalone=True)
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli(sys.argv[1:]))
