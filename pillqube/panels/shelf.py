"""File shelf panel: path-only holding area, drag-in/drag-out, preview grid, and context menu."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import stat
from typing import Any, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

import cairo

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import DATA_DIR, PanelId
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

SHELF_FILENAME = "shelf.json"
MAX_ITEMS = 100
TILE_MIN_PX = 84
TILE_HEIGHT_PX = 82
PICTURE_PX = 44
THUMB_DECODE_PX = 88  # 44 px × 2 for crisp HiDPI scaling
MAX_THUMB_SOURCE_BYTES = 15 * 1024 * 1024  # 15 MiB read cap
KEEP_PART = 0.6
MOVED_AFTER_MS = 1500
DRAG_LEAVE_GRACE_MS = 40

_IMAGE_EXTS: frozenset[str] = frozenset(
    (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff")
)
_CONVERTIBLE_EXTS: frozenset[str] = frozenset(
    (
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".gif",
        ".tif",
        ".tiff",
        ".svg",
        ".heic",
        ".avif",
        ".pdf",
        ".doc",
        ".docx",
        ".odt",
        ".rtf",
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".xls",
        ".xlsx",
        ".ods",
        ".ppt",
        ".pptx",
        ".odp",
        ".mp3",
        ".wav",
        ".flac",
        ".ogg",
        ".m4a",
        ".aac",
        ".opus",
        ".mp4",
        ".mkv",
        ".webm",
        ".avi",
        ".mov",
    )
)


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _norm_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm.startswith("//") and not norm.startswith("///"):
        return norm[1:]
    return norm


# --- Domain model & pure helpers ---


@dataclass(frozen=True)
class Item:
    """Single file or folder reference held on the shelf."""

    path: str
    out: bool = False

    @property
    def name(self) -> str:
        basename = Path(self.path).name
        return basename if basename else self.path

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "out": bool(self.out)}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Item]:
        if not isinstance(raw, dict):
            return None
        path = raw.get("path")
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return None
        norm = _norm_path(path)
        if not os.path.isabs(norm):
            return None
        out = raw.get("out", False)
        return cls(path=norm, out=bool(out) if isinstance(out, bool) else False)


def same_path(a: str, b: str) -> bool:
    """Compare two Linux paths after normalization."""
    return _norm_path(a) == _norm_path(b)


def with_items(existing: list[Item], incoming: list[str]) -> tuple[list[Item], bool]:
    """Append unique absolute paths up to ``MAX_ITEMS``; return ``(items, all_fit)``."""
    out = list(existing)
    all_fit = True
    for raw_path in incoming:
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            continue
        norm = _norm_path(raw_path)
        if not os.path.isabs(norm):
            continue
        if any(same_path(item.path, norm) for item in out):
            continue
        if len(out) >= MAX_ITEMS:
            all_fit = False
            continue
        out.append(Item(path=norm, out=False))
    return (out, all_fit)


def without_moved(
    items: list[Item],
    looked: list[tuple[str, bool]],
) -> list[Item]:
    """Drop items flagged ``out`` that are now gone; reset ``out`` if still present."""
    exists_map = {_norm_path(path): exists for path, exists in looked}
    updated: list[Item] = []
    for item in items:
        key = _norm_path(item.path)
        exists = exists_map.get(key)
        if item.out and exists is False:
            continue
        if item.out and exists is True:
            updated.append(Item(path=item.path, out=False))
        else:
            updated.append(item)
    return updated


def is_convertible_path(path: str) -> bool:
    """Return True if ``path`` looks like a regular convertible file."""
    ext = Path(path).suffix.lower()
    if ext not in _CONVERTIBLE_EXTS:
        return False
    return not os.path.isdir(path)


def _uris_to_local_paths(uris: list[str]) -> list[str]:
    paths: list[str] = []
    for uri in uris:
        parsed = urlparse(uri.strip())
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            continue
        raw = url2pathname(parsed.path)
        if not raw or "\x00" in raw or not os.path.isabs(raw):
            continue
        paths.append(_norm_path(raw))
    return paths


def _paths_to_uris(paths: list[str]) -> list[str]:
    uris: list[str] = []
    for raw_path in paths:
        if not os.path.isabs(raw_path) or "\x00" in raw_path:
            continue
        try:
            uris.append(Path(raw_path).as_uri())
        except ValueError:
            continue
    return uris


def _parse_shelf_data(raw: Any) -> tuple[list[Item], bool]:
    if not isinstance(raw, dict):
        return ([], False)
    raw_items = raw.get("items")
    items: list[Item] = []
    if isinstance(raw_items, list):
        seen: set[str] = set()
        for entry in raw_items:
            item = Item.from_dict(entry)
            if item is None or item.path in seen:
                continue
            seen.add(item.path)
            items.append(item)
            if len(items) >= MAX_ITEMS:
                break
    moves_raw = raw.get("moves", False)
    moves = bool(moves_raw) if isinstance(moves_raw, bool) else False
    return (items, moves)


def _reveal_in_file_manager(path: str) -> None:
    """Highlight ``path`` via freedesktop FileManager1, falling back to its parent folder."""
    if not os.path.isabs(path) or "\x00" in path:
        return
    try:
        file_uri = Path(path).as_uri()
    except ValueError:
        return

    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
            | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1",
            None,
        )
        proxy.call_sync(
            "ShowItems",
            GLib.Variant("(ass)", ([file_uri], "")),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return
    except GLib.Error as exc:
        logger.debug("FileManager1 ShowItems unavailable: %s", exc)

    folder = Path(path) if os.path.isdir(path) else Path(path).parent
    try:
        Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not open folder for %s: %s", path, exc)


def _open_default(path: str) -> bool:
    if not os.path.isabs(path) or "\x00" in path or not os.path.exists(path):
        return False
    try:
        return bool(Gio.AppInfo.launch_default_for_uri(Path(path).as_uri(), None))
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not open %s: %s", path, exc)
        return False


def _decode_thumbnail(
    raw_bytes: bytes, target_px: int = THUMB_DECODE_PX
) -> Optional[GdkPixbuf.Pixbuf]:
    """Decode raw image bytes straight into a small aspect-fit, EXIF-oriented Pixbuf."""
    if not raw_bytes:
        return None
    loader = GdkPixbuf.PixbufLoader()
    closed = False

    def _on_size_prepared(ldr: GdkPixbuf.PixbufLoader, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            return
        if width <= target_px and height <= target_px:
            return
        scale = min(target_px / float(width), target_px / float(height))
        ldr.set_size(max(1, int(round(width * scale))), max(1, int(round(height * scale))))

    loader.connect("size-prepared", _on_size_prepared)
    try:
        loader.write(raw_bytes)
        loader.close()
        closed = True
        pb = loader.get_pixbuf()
        if pb is None:
            return None
        oriented = pb.apply_embedded_orientation()
        return oriented if oriented is not None else pb
    except GLib.Error:
        return None
    finally:
        if not closed:
            try:
                loader.close()
            except GLib.Error:
                pass


def _inspect_paths(
    all_paths: list[str],
    bare_paths: list[str],
) -> tuple[list[tuple[str, bool]], dict[str, GdkPixbuf.Pixbuf], dict[str, Gio.Icon]]:
    """Background worker: check existence, decode bounded image thumbnails, and lookup icons."""
    looked: list[tuple[str, bool]] = []
    exists_map: dict[str, bool] = {}
    for path in all_paths:
        ok = os.path.exists(path)
        looked.append((path, ok))
        exists_map[path] = ok

    thumbs: dict[str, GdkPixbuf.Pixbuf] = {}
    icons: dict[str, Gio.Icon] = {}
    for path in bare_paths:
        if not exists_map.get(path, False):
            continue
        p = Path(path)
        try:
            st = p.stat()
        except OSError:
            continue

        is_reg = stat.S_ISREG(st.st_mode)
        if is_reg and p.suffix.lower() in _IMAGE_EXTS and 0 < st.st_size <= MAX_THUMB_SOURCE_BYTES:
            try:
                with p.open("rb") as handle:
                    raw = handle.read(MAX_THUMB_SOURCE_BYTES + 1)
                if len(raw) <= MAX_THUMB_SOURCE_BYTES:
                    pb = _decode_thumbnail(raw, THUMB_DECODE_PX)
                    if pb is not None:
                        thumbs[path] = pb
                        continue
            except OSError:
                pass

        try:
            gfile = Gio.File.new_for_path(path)
            info = gfile.query_info("standard::icon", Gio.FileQueryInfoFlags.NONE, None)
            gicon = info.get_icon()
            if gicon is not None:
                icons[path] = gicon
                continue
        except GLib.Error:
            pass

        if stat.S_ISDIR(st.st_mode):
            icons[path] = Gio.ThemedIcon.new("folder-symbolic")
        else:
            ctype, _uncertain = Gio.content_type_guess(path, None)
            if ctype:
                icons[path] = Gio.content_type_get_icon(ctype)
            else:
                icons[path] = Gio.ThemedIcon.new("text-x-generic-symbolic")

    return (looked, thumbs, icons)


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


# --- Shelf Panel ---


class ShelfPanel(BasePanel):
    """GTK 3 File shelf tab holding file paths for easy dragging between apps."""

    panel_id = PanelId.SHELF

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._items: list[Item] = []
        self._moves: bool = False
        self._file: Optional[Path] = None
        self._loaded: bool = False
        self._store_locked: bool = False
        self._gone: set[str] = set()
        self._thumbs: dict[str, GdkPixbuf.Pixbuf] = {}
        self._icons: dict[str, Gio.Icon] = {}
        self._trouble: Optional[str] = None
        self._stopped: bool = False
        self._menu_open: bool = False

        # Drag state
        self._drag_over: bool = False
        self._hover_tools: bool = False
        self._drop_in_progress: bool = False
        self._drop_to_tools: bool = False
        self._dragging_out: bool = False
        self._drag_out_paths: list[str] = []
        self._drag_all_moves: Optional[bool] = None
        self._pressed_path: Optional[str] = None
        self._press_dragged: bool = False
        self._drag_leave_timer: Optional[int] = None
        self._look_timer: Optional[int] = None
        self._look_seq: int = 0

        # UI cache signatures
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._tiles_sig: Optional[tuple[Any, ...]] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

    # --- Theme & CSS ---

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _tools_enabled(self) -> bool:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return False
        return PanelId.TOOLS.value in cfg.panels

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        card_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        card_empty = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x0C)
        card_gone = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x08)
        card_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1A)
        pill_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        pill_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        switch_on = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x40)
        zone_on = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x3A)

        css = f"""
        .pq-shelf-empty {{
            background-color: {card_empty.to_css()};
            border-radius: 14px;
        }}
        .pq-shelf-zone {{
            background-color: {card_bg.to_css()};
            border-radius: 14px;
            padding: 12px;
        }}
        .pq-shelf-zone-on {{
            background-color: {zone_on.to_css()};
        }}
        .pq-shelf-zone-icon {{
            color: {theme.subtext.to_css()};
        }}
        .pq-shelf-zone-on .pq-shelf-zone-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-shelf-sign-title {{
            color: {theme.text.to_css()};
            font-size: 13.5px;
            font-weight: 600;
        }}
        .pq-shelf-sign-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-shelf-count {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        .pq-shelf-pill {{
            background-image: none;
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 13px;
            padding: 3px 12px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 24px;
        }}
        .pq-shelf-pill:hover {{
            background-color: {pill_hover.to_css()};
        }}
        .pq-shelf-accent-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-shelf-switch {{
            background-color: {card_bg.to_css()};
            border-radius: 13px;
            padding: 2px;
        }}
        .pq-shelf-switch button {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 11px;
            padding: 2px 11px;
            font-size: 11.5px;
            font-weight: 600;
            min-height: 22px;
        }}
        .pq-shelf-switch button:hover {{
            color: {theme.text.to_css()};
        }}
        .pq-shelf-switch button.pq-shelf-switch-on {{
            background-color: {switch_on.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-shelf-flow child {{
            padding: 0;
            background: transparent;
            border: none;
        }}
        .pq-shelf-tile {{
            background-color: {card_bg.to_css()};
            border-radius: 10px;
        }}
        .pq-shelf-tile:hover {{
            background-color: {card_hover.to_css()};
        }}
        .pq-shelf-tile-gone {{
            background-color: {card_gone.to_css()};
            border-radius: 10px;
        }}
        .pq-shelf-tile-name {{
            color: {theme.text.to_css()};
            font-size: 11px;
        }}
        .pq-shelf-tile-gone .pq-shelf-tile-name {{
            color: {theme.subtext.to_css()};
        }}
        .pq-shelf-rm {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 10px;
            min-width: 18px;
            min-height: 18px;
            padding: 0;
        }}
        .pq-shelf-rm:hover {{
            background-color: {pill_bg.to_css()};
            color: {theme.text.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("shelf CSS update failed: %s", exc)

    # --- UI construction ---

    def build(self) -> Gtk.Widget:
        screen = Gdk.Screen.get_default()
        if screen is not None and not self._css_attached:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                self._css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
            )
            self._css_attached = True

        self._drop_host = Gtk.EventBox()
        self._drop_host.set_visible_window(False)
        self._drop_host.drag_dest_set(Gtk.DestDefaults(0), [], Gdk.DragAction.COPY)
        self._drop_host.drag_dest_add_uri_targets()
        self._drop_host.connect("drag-motion", self._on_drag_motion)
        self._drop_host.connect("drag-leave", self._on_drag_leave)
        self._drop_host.connect("drag-drop", self._on_drag_drop)
        self._drop_host.connect("drag-data-received", self._on_drag_data_received)

        self._root_stack = Gtk.Stack()
        self._root_stack.set_transition_type(Gtk.StackTransitionType.NONE)

        # 1. Empty / locked state
        empty_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        empty_card.get_style_context().add_class("pq-shelf-empty")
        empty_card.set_valign(Gtk.Align.FILL)
        empty_card.set_halign(Gtk.Align.FILL)
        empty_inner, self._empty_title, self._empty_sub = self._build_sign(
            "folder-download-symbolic",
            "Drop files here",
            "Then go to another folder or app and drag them out again",
        )
        empty_card.pack_start(empty_inner, True, True, 0)
        self._root_stack.add_named(empty_card, "empty")

        # 2. Filled state (header + scrollable tile grid)
        filled_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._count_lbl = Gtk.Label()
        self._count_lbl.get_style_context().add_class("pq-shelf-count")
        self._count_lbl.set_xalign(0.0)
        self._count_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._count_lbl.set_margin_start(2)

        # Copy / Move segmented switch
        sw_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        sw_box.get_style_context().add_class("pq-shelf-switch")
        self._copy_btn = Gtk.Button(label="Copy")
        self._copy_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._copy_btn.set_focus_on_click(False)
        self._copy_btn.connect("clicked", self._on_set_moves, False)
        self._move_btn = Gtk.Button(label="Move")
        self._move_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._move_btn.set_focus_on_click(False)
        self._move_btn.connect("clicked", self._on_set_moves, True)
        sw_box.pack_start(self._copy_btn, False, False, 0)
        sw_box.pack_start(self._move_btn, False, False, 0)

        # Drag-all pill (EventBox supports clean hold-to-drag AND click notice)
        self._drag_all_box = Gtk.EventBox()
        self._drag_all_box.set_visible_window(True)
        self._drag_all_box.get_style_context().add_class("pq-shelf-pill")
        self._drag_all_box.set_tooltip_text("Hold and drag all shelf items into another app")
        self._drag_all_box.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self._drag_all_box.set_no_show_all(True)
        drag_all_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        drag_all_icon = Gtk.Image.new_from_icon_name("edit-copy-symbolic", Gtk.IconSize.MENU)
        drag_all_icon.set_pixel_size(12)
        drag_all_icon.get_style_context().add_class("pq-shelf-accent-icon")
        drag_all_lbl = Gtk.Label(label="Drag all")
        drag_all_inner.pack_start(drag_all_icon, False, False, 0)
        drag_all_inner.pack_start(drag_all_lbl, False, False, 0)
        drag_all_inner.show_all()
        self._drag_all_box.add(drag_all_inner)
        self._drag_all_box.connect("button-press-event", self._on_drag_all_press)
        self._drag_all_box.connect("button-release-event", self._on_drag_all_release)
        self._drag_all_box.connect("drag-begin", self._on_drag_all_begin)
        self._drag_all_box.connect("drag-data-get", self._on_drag_data_get)
        self._drag_all_box.connect("drag-data-delete", self._on_drag_data_delete)
        self._drag_all_box.connect("drag-end", self._on_drag_end)

        clear_btn = Gtk.Button(label="Clear")
        clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        clear_btn.set_focus_on_click(False)
        clear_btn.get_style_context().add_class("pq-shelf-pill")
        clear_btn.connect("clicked", self._on_clear_clicked)

        head.pack_start(self._count_lbl, True, True, 0)
        head.pack_end(clear_btn, False, False, 0)
        head.pack_end(self._drag_all_box, False, False, 0)
        head.pack_end(sw_box, False, False, 0)

        self._tiles_box = Gtk.FlowBox()
        self._tiles_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._tiles_box.set_homogeneous(True)
        self._tiles_box.set_column_spacing(6)
        self._tiles_box.set_row_spacing(6)
        self._tiles_box.set_min_children_per_line(1)
        self._tiles_box.set_max_children_per_line(10)
        self._tiles_box.set_valign(Gtk.Align.START)
        self._tiles_box.get_style_context().add_class("pq-shelf-flow")

        self._tiles_scroll = Gtk.ScrolledWindow()
        self._tiles_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._tiles_scroll.set_overlay_scrolling(True)
        self._tiles_scroll.add(self._tiles_box)

        filled_vbox.pack_start(head, False, False, 0)
        filled_vbox.pack_start(self._tiles_scroll, True, True, 0)
        self._root_stack.add_named(filled_vbox, "filled")

        # 3. Drop zones stack: full Keep zone, or exact 60/40 Keep/Convert grid
        self._zones_stack = Gtk.Stack()
        self._zones_stack.set_transition_type(Gtk.StackTransitionType.NONE)

        keep_only = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        keep_only.get_style_context().add_class("pq-shelf-zone")
        keep_only.get_style_context().add_class("pq-shelf-zone-on")
        ko_sign, _ko_t, _ko_d = self._build_sign(
            "folder-download-symbolic",
            "Keep on the shelf",
            "To drag out again anywhere",
        )
        keep_only.pack_start(ko_sign, True, True, 0)
        self._zones_stack.add_named(keep_only, "keep")

        zones_split = Gtk.Grid()
        zones_split.set_column_homogeneous(True)
        zones_split.set_column_spacing(6)
        self._keep_zone = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._keep_zone.get_style_context().add_class("pq-shelf-zone")
        self._keep_zone.set_hexpand(True)
        self._keep_zone.set_vexpand(True)
        kz_sign, _kz_t, _kz_d = self._build_sign(
            "folder-download-symbolic",
            "Keep on the shelf",
            "To drag out again anywhere",
        )
        self._keep_zone.pack_start(kz_sign, True, True, 0)

        self._convert_zone = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._convert_zone.get_style_context().add_class("pq-shelf-zone")
        self._convert_zone.set_hexpand(True)
        self._convert_zone.set_vexpand(True)
        cv_sign, _cv_t, _cv_d = self._build_sign(
            "emblem-synchronizing-symbolic",
            "Convert",
            "Into another format",
        )
        self._convert_zone.pack_start(cv_sign, True, True, 0)

        zones_split.attach(self._keep_zone, 0, 0, 3, 1)
        zones_split.attach(self._convert_zone, 3, 0, 2, 1)
        self._zones_stack.add_named(zones_split, "split")

        self._root_stack.add_named(self._zones_stack, "zones")

        self._drop_host.add(self._root_stack)
        self._apply_css()
        self._drop_host.show_all()
        self._drag_all_moves = self._moves
        self._sync_drag_source(self._drag_all_box)
        self._refresh_ui()
        return self._drop_host

    def _build_sign(
        self, icon_name: str, title: str, detail: str
    ) -> tuple[Gtk.Widget, Gtk.Label, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.DIALOG)
        img.set_pixel_size(30)
        img.get_style_context().add_class("pq-shelf-zone-icon")
        t_lbl = Gtk.Label(label=title)
        t_lbl.get_style_context().add_class("pq-shelf-sign-title")
        t_lbl.set_justify(Gtk.Justification.CENTER)
        d_lbl = Gtk.Label(label=detail)
        d_lbl.get_style_context().add_class("pq-shelf-sign-sub")
        d_lbl.set_line_wrap(True)
        d_lbl.set_justify(Gtk.Justification.CENTER)
        box.pack_start(img, False, False, 2)
        box.pack_start(t_lbl, False, False, 0)
        box.pack_start(d_lbl, False, False, 0)
        return (box, t_lbl, d_lbl)

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        if not self._loaded or self._store_locked:
            self._ensure_loaded()
        self._theme_sig = None
        self._apply_css()
        self._tiles_sig = None
        self._refresh_ui()
        self._look_async(delay_ms=0)

    def on_close(self) -> None:
        super().on_close()
        self._drag_over = False
        self._hover_tools = False
        self._trouble = None
        self._pressed_path = None
        self._cancel_drag_leave_timer()
        if self._widget is not None:
            adj = self._tiles_scroll.get_vadjustment()
            if adj is not None:
                adj.set_value(0.0)

    def on_rest(self) -> None:
        if not self._is_open:
            self._thumbs.clear()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._apply_css()
            if self._is_open and self._widget is not None and self._drag_over:
                self._refresh_ui()
        elif event_name == "shelf_files" and isinstance(payload, list):
            if not self._loaded or self._store_locked:
                self._ensure_loaded()
            self._take([str(p) for p in payload])

    def holds_open(self) -> bool:
        return self._dragging_out or self._drag_over or self._menu_open

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_drag_leave_timer()
        if self._look_timer is not None:
            GLib.source_remove(self._look_timer)
            self._look_timer = None
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Persistence & state ---

    def _ensure_loaded(self) -> None:
        path = DATA_DIR / SHELF_FILENAME
        self._file = path
        try:
            raw = kept.try_load(path, dict, expected_type=dict)
        except kept.SealedFileError as exc:
            logger.warning("shelf.json is sealed and locked: %s", exc)
            self._store_locked = True
            self._loaded = False
            self._trouble = "Shelf is locked — unlock your keyring"
            return
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(path)
                except OSError:
                    pass
            self._store_locked = False
            self._loaded = True
            self._items = []
            self._moves = False
            return

        session_items = list(self._items)
        loaded_items, moves = _parse_shelf_data(raw)
        if session_items:
            merged, _all_fit = with_items(loaded_items, [it.path for it in session_items])
            self._items = merged
            self._store_locked = False
            self._loaded = True
            self._moves = moves
            self._trouble = None
            self._save()
            return

        self._items = loaded_items
        self._moves = moves
        self._store_locked = False
        self._loaded = True
        if self._trouble == "Shelf is locked — unlock your keyring":
            self._trouble = None

    def _save(self) -> None:
        if self._file is None or self._store_locked:
            return
        payload = {
            "items": [item.to_dict() for item in self._items],
            "moves": bool(self._moves),
        }
        use_seal = kept.has_sealer() or kept.is_sealed_file(self._file)
        try:
            kept.save(self._file, payload, seal=use_seal)
        except kept.SealedFileError as exc:
            logger.warning("shelf save skipped (keyring locked): %s", exc)
            self._trouble = "Keyring locked — not saved"
        except Exception as exc:  # noqa: BLE001
            logger.debug("keeping shelf failed: %s", exc)

    def _set_items(self, items: list[Item]) -> None:
        if items == self._items:
            return
        self._items = items
        valid_paths = {item.path for item in self._items}
        self._thumbs = {k: v for k, v in self._thumbs.items() if k in valid_paths}
        self._icons = {k: v for k, v in self._icons.items() if k in valid_paths}
        self._gone = {p for p in self._gone if p in valid_paths}
        self._save()
        self._tiles_sig = None

    def _take(self, files: list[str]) -> None:
        updated, all_fit = with_items(self._items, files)
        if self._store_locked:
            self._trouble = "Shelf is locked — kept for this session"
        else:
            self._trouble = None if all_fit else "The shelf is full"
        incoming_set = {_norm_path(p) for p in files}
        self._gone -= incoming_set
        self._set_items(updated)
        self._refresh_ui()
        self._look_async(delay_ms=0)

    def _look_async(self, *, delay_ms: int) -> None:
        if self._stopped or not self._items:
            return
        if self._look_timer is not None:
            GLib.source_remove(self._look_timer)
            self._look_timer = None
        if delay_ms > 0:
            self._look_timer = GLib.timeout_add(delay_ms, self._on_look_timer)
            return
        self._run_look()

    def _on_look_timer(self) -> bool:
        self._look_timer = None
        self._run_look()
        return False

    def _run_look(self) -> None:
        if self._stopped or not self._items:
            return
        self._look_seq += 1
        seq = self._look_seq
        all_paths = [item.path for item in self._items]
        bare_paths = [
            path
            for path in all_paths
            if path not in self._thumbs and path not in self._icons
        ]

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or seq != self._look_seq:
                return
            looked, thumbs, icons = result
            valid = {item.path for item in self._items}
            self._gone = {path for path, exists in looked if not exists and path in valid}
            for path, pb in thumbs.items():
                if path in valid:
                    self._thumbs[path] = pb
            for path, gicon in icons.items():
                if path in valid:
                    self._icons[path] = gicon
            self._set_items(without_moved(self._items, looked))
            self._tiles_sig = None
            if self._is_open and self._widget is not None:
                self._refresh_ui()

        run_background(lambda: _inspect_paths(all_paths, bare_paths), _done)

    # --- UI rendering ---

    def _sync_drag_source(self, widget: Gtk.Widget) -> None:
        action = Gdk.DragAction.MOVE if self._moves else Gdk.DragAction.COPY
        widget.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [], action)
        widget.drag_source_add_uri_targets()

    def _refresh_ui(self) -> None:
        if self._widget is None:
            return

        if self._drag_over:
            show_convert = self._tools_enabled()
            if show_convert:
                self._zones_stack.set_visible_child_name("split")
                keep_ctx = self._keep_zone.get_style_context()
                conv_ctx = self._convert_zone.get_style_context()
                if self._hover_tools:
                    keep_ctx.remove_class("pq-shelf-zone-on")
                    conv_ctx.add_class("pq-shelf-zone-on")
                else:
                    keep_ctx.add_class("pq-shelf-zone-on")
                    conv_ctx.remove_class("pq-shelf-zone-on")
            else:
                self._zones_stack.set_visible_child_name("keep")
            self._root_stack.set_visible_child_name("zones")
            return

        if not self._items:
            if self._store_locked:
                self._empty_title.set_text("Shelf is locked")
                self._empty_sub.set_text("Unlock your keyring and reopen this tab to restore it")
            else:
                self._empty_title.set_text("Drop files here")
                self._empty_sub.set_text(
                    "Then go to another folder or app and drag them out again"
                )
            self._root_stack.set_visible_child_name("empty")
            return

        self._root_stack.set_visible_child_name("filled")
        self._count_lbl.set_text(
            self._trouble if self._trouble else f"{len(self._items)} on the shelf"
        )
        self._drag_all_box.set_visible(len(self._items) > 1)
        if self._drag_all_moves != self._moves:
            self._drag_all_moves = self._moves
            self._sync_drag_source(self._drag_all_box)

        copy_ctx = self._copy_btn.get_style_context()
        move_ctx = self._move_btn.get_style_context()
        if self._moves:
            copy_ctx.remove_class("pq-shelf-switch-on")
            move_ctx.add_class("pq-shelf-switch-on")
        else:
            copy_ctx.add_class("pq-shelf-switch-on")
            move_ctx.remove_class("pq-shelf-switch-on")

        sig = (
            self._moves,
            tuple(
                (
                    it.path,
                    it.path in self._gone,
                    it.path in self._thumbs,
                    it.path in self._icons,
                )
                for it in self._items
            ),
        )
        if sig == self._tiles_sig:
            return
        self._tiles_sig = sig

        _clear_children(self._tiles_box)
        for item in self._items:
            self._tiles_box.add(self._build_tile(item))
        for child in self._tiles_box.get_children():
            child.set_can_focus(False)
        self._tiles_box.show_all()

    def _build_tile(self, item: Item) -> Gtk.Widget:
        gone = item.path in self._gone

        overlay = Gtk.Overlay()
        overlay.set_size_request(TILE_MIN_PX, TILE_HEIGHT_PX)

        tile_evt = Gtk.EventBox()
        tile_evt.set_visible_window(True)
        tile_evt.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        tile_evt.get_style_context().add_class(
            "pq-shelf-tile-gone" if gone else "pq-shelf-tile"
        )
        tile_evt.set_tooltip_text("Not there now" if gone else item.path)

        if not gone:
            self._sync_drag_source(tile_evt)
            tile_evt.connect("drag-begin", self._on_tile_drag_begin, item.path)
            tile_evt.connect("drag-data-get", self._on_drag_data_get)
            tile_evt.connect("drag-data-delete", self._on_drag_data_delete)
            tile_evt.connect("drag-end", self._on_drag_end)
        tile_evt.connect("button-press-event", self._on_tile_press, item)
        tile_evt.connect("button-release-event", self._on_tile_release, item.path)

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        col.set_valign(Gtk.Align.CENTER)
        col.set_halign(Gtk.Align.FILL)
        col.set_margin_start(6)
        col.set_margin_end(6)
        col.set_margin_top(8)
        col.set_margin_bottom(6)

        thumb = self._thumbs.get(item.path) if not gone else None
        if thumb is not None:
            pic = Gtk.DrawingArea()
            pic.set_size_request(PICTURE_PX, PICTURE_PX)
            pic.set_halign(Gtk.Align.CENTER)
            pic.connect("draw", self._draw_thumb, thumb)
            col.pack_start(pic, False, False, 0)
        else:
            gicon = self._icons.get(item.path) if not gone else None
            if gicon is not None:
                img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.DIALOG)
            else:
                img = Gtk.Image.new_from_icon_name(
                    "text-x-generic-symbolic", Gtk.IconSize.DIALOG
                )
            img.set_pixel_size(34)
            img.set_size_request(PICTURE_PX, PICTURE_PX)
            col.pack_start(img, False, False, 0)

        lbl = Gtk.Label(label="Not there now" if gone else item.name)
        lbl.get_style_context().add_class("pq-shelf-tile-name")
        lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        lbl.set_max_width_chars(14)
        lbl.set_justify(Gtk.Justification.CENTER)
        col.pack_start(lbl, False, False, 0)

        tile_evt.add(col)
        overlay.add(tile_evt)

        # Tiny × button pinned to top-right
        rm_btn = Gtk.Button()
        rm_btn.set_relief(Gtk.ReliefStyle.NONE)
        rm_btn.set_focus_on_click(False)
        rm_btn.set_halign(Gtk.Align.END)
        rm_btn.set_valign(Gtk.Align.START)
        rm_btn.set_margin_top(2)
        rm_btn.set_margin_end(2)
        rm_btn.set_tooltip_text("Remove from shelf")
        rm_btn.get_style_context().add_class("pq-shelf-rm")
        rm_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        rm_icon.set_pixel_size(11)
        rm_btn.set_image(rm_icon)
        rm_btn.connect("clicked", self._on_remove_clicked, item.path)
        overlay.add_overlay(rm_btn)

        return overlay

    def _draw_thumb(
        self,
        widget: Gtk.DrawingArea,
        cr: cairo.Context,
        pixbuf: GdkPixbuf.Pixbuf,
    ) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        pw = float(pixbuf.get_width())
        ph = float(pixbuf.get_height())
        if aw <= 0 or ah <= 0 or pw <= 0 or ph <= 0:
            return False

        scale = min(aw / pw, ah / ph)
        dw = pw * scale
        dh = ph * scale
        ox = (aw - dw) / 2.0
        oy = (ah - dh) / 2.0

        cr.save()
        _rounded_rect(cr, ox, oy, dw, dh, 4.0)
        cr.clip()
        cr.translate(ox, oy)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0.0, 0.0)
        cr.paint()
        cr.restore()
        return False

    # --- Context menu & Quick Preview ---

    def _open_preview(self, path: str) -> None:
        siblings = [item.path for item in self._items if item.path not in self._gone]
        try:
            from pillqube.preview import preview_file

            preview_file(path, siblings=siblings, theme=self._theme())
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not open preview for %s: %s", path, exc)

    def _copy_path(self, path: str) -> None:
        clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        if clip is not None:
            clip.set_text(path, -1)
            clip.store()

    def _show_tile_menu(self, event: Gdk.EventButton, item: Item) -> None:
        gone = item.path in self._gone
        menu = Gtk.Menu()

        if not gone:
            prv_item = Gtk.MenuItem(label="Quick Preview")
            prv_item.connect("activate", lambda _w, p=item.path: self._open_preview(p))
            menu.append(prv_item)

            open_item = Gtk.MenuItem(label="Open")
            open_item.connect(
                "activate",
                lambda _w, p=item.path: run_background(lambda target=p: _open_default(target)),
            )
            menu.append(open_item)

            reveal_item = Gtk.MenuItem(label="Show in folder")
            reveal_item.connect(
                "activate",
                lambda _w, p=item.path: run_background(lambda target=p: _reveal_in_file_manager(target)),
            )
            menu.append(reveal_item)

        copy_item = Gtk.MenuItem(label="Copy path")
        copy_item.connect("activate", lambda _w, p=item.path: self._copy_path(p))
        menu.append(copy_item)

        menu.append(Gtk.SeparatorMenuItem())

        rm_item = Gtk.MenuItem(label="Remove from shelf")
        rm_item.connect("activate", lambda _w, p=item.path: self._on_remove_clicked(None, p))
        menu.append(rm_item)

        self._menu_open = True
        menu.connect("deactivate", lambda _m: setattr(self, "_menu_open", False))
        menu.show_all()
        menu.popup_at_pointer(event)

    # --- Header & tile callbacks ---

    def _on_set_moves(self, _button: Gtk.Button, moves: bool) -> None:
        if self._moves == moves:
            return
        self._moves = moves
        self._trouble = None
        self._save()
        self._tiles_sig = None
        self._refresh_ui()

    def _on_clear_clicked(self, _button: Gtk.Button) -> None:
        self._trouble = None
        self._set_items([])
        self._refresh_ui()

    def _on_remove_clicked(self, _button: Any, path: str) -> None:
        self._trouble = None
        updated = [item for item in self._items if not same_path(item.path, path)]
        self._set_items(updated)
        self._refresh_ui()

    def _on_tile_press(
        self, _widget: Gtk.Widget, event: Gdk.EventButton, item: Item
    ) -> bool:
        if event.button == 3:
            self._pressed_path = None
            self._show_tile_menu(event, item)
            return True
        if event.button == 1:
            self._pressed_path = item.path
            self._press_dragged = False
        return False

    def _on_tile_release(
        self,
        _widget: Gtk.Widget,
        event: Gdk.EventButton,
        path: str,
    ) -> bool:
        pressed = self._pressed_path
        self._pressed_path = None
        if event.button != 1 or self._press_dragged or pressed != path:
            return False
        if path in self._gone:
            return True
        run_background(lambda p=path: _reveal_in_file_manager(p))
        return True

    def _on_drag_all_press(self, _widget: Gtk.Widget, _event: Gdk.EventButton) -> bool:
        self._press_dragged = False
        return False

    def _on_drag_all_release(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 1 and not self._press_dragged:
            self._trouble = "Hold it down and drag"
            self._refresh_ui()
        return True

    # --- Drag OUT callbacks ---

    def _on_tile_drag_begin(
        self,
        _widget: Gtk.Widget,
        _ctx: Gdk.DragContext,
        path: str,
    ) -> None:
        self._press_dragged = True
        self._pressed_path = None
        self._dragging_out = True
        self._trouble = None
        self._drag_out_paths = [] if path in self._gone else [path]

    def _on_drag_all_begin(self, _widget: Gtk.Widget, _ctx: Gdk.DragContext) -> None:
        self._press_dragged = True
        self._dragging_out = True
        self._trouble = None
        self._drag_out_paths = [
            item.path for item in self._items if item.path not in self._gone
        ]

    def _on_drag_data_get(
        self,
        _widget: Gtk.Widget,
        _ctx: Gdk.DragContext,
        selection: Gtk.SelectionData,
        _info: int,
        _time: int,
    ) -> None:
        live_paths = [p for p in self._drag_out_paths if os.path.exists(p)]
        uris = _paths_to_uris(live_paths)
        if uris:
            selection.set_uris(uris)

    def _on_drag_data_delete(self, _widget: Gtk.Widget, _ctx: Gdk.DragContext) -> None:
        # Target reported a move; only drop our path entries (never delete files ourselves).
        if not self._moves or not self._drag_out_paths:
            return
        moved_set = {_norm_path(p) for p in self._drag_out_paths}
        updated = [item for item in self._items if _norm_path(item.path) not in moved_set]
        self._set_items(updated)
        self._drag_out_paths = []
        self._refresh_ui()

    def _on_drag_end(self, _widget: Gtk.Widget, ctx: Gdk.DragContext) -> None:
        paths = list(self._drag_out_paths)
        self._dragging_out = False
        self._drag_out_paths = []
        if not self._moves or not paths:
            return
        selected = ctx.get_selected_action()
        if selected == Gdk.DragAction.MOVE:
            moved_set = {_norm_path(p) for p in paths}
            updated = [
                Item(path=item.path, out=item.out or (_norm_path(item.path) in moved_set))
                for item in self._items
            ]
            self._set_items(updated)
            self._look_async(delay_ms=MOVED_AFTER_MS)
        self._refresh_ui()

    # --- Drag IN callbacks ---

    def _is_tools_zone(self, x: float, width: float) -> bool:
        if not self._tools_enabled() or width <= 0.0:
            return False
        return x >= (width * KEEP_PART)

    def _cancel_drag_leave_timer(self) -> None:
        if self._drag_leave_timer is not None:
            GLib.source_remove(self._drag_leave_timer)
            self._drag_leave_timer = None

    def _on_drag_motion(
        self,
        widget: Gtk.Widget,
        ctx: Gdk.DragContext,
        x: int,
        _y: int,
        timestamp: int,
    ) -> bool:
        if self._dragging_out:
            return False
        has_uri = any(atom.name() == "text/uri-list" for atom in ctx.list_targets())
        if not has_uri:
            return False

        self._cancel_drag_leave_timer()
        Gdk.drag_status(ctx, Gdk.DragAction.COPY, timestamp)
        hover_tools = self._is_tools_zone(float(x), float(widget.get_allocated_width()))
        if not self._drag_over or hover_tools != self._hover_tools:
            self._drag_over = True
            self._hover_tools = hover_tools
            self._refresh_ui()
        return True

    def _on_drag_leave(
        self,
        _widget: Gtk.Widget,
        _ctx: Gdk.DragContext,
        _timestamp: int,
    ) -> None:
        self._cancel_drag_leave_timer()
        # Delay clearing slightly because GTK 3 fires drag-leave right before drag-drop.
        self._drag_leave_timer = GLib.timeout_add(
            DRAG_LEAVE_GRACE_MS, self._on_drag_leave_timeout
        )

    def _on_drag_leave_timeout(self) -> bool:
        self._drag_leave_timer = None
        if not self._drop_in_progress and self._drag_over:
            self._drag_over = False
            self._hover_tools = False
            self._refresh_ui()
        return False

    def _on_drag_drop(
        self,
        widget: Gtk.Widget,
        ctx: Gdk.DragContext,
        x: int,
        _y: int,
        timestamp: int,
    ) -> bool:
        if self._dragging_out:
            return False
        target = next(
            (atom for atom in ctx.list_targets() if atom.name() == "text/uri-list"),
            None,
        )
        if target is None:
            return False

        self._cancel_drag_leave_timer()
        self._drop_in_progress = True
        self._drop_to_tools = self._is_tools_zone(float(x), float(widget.get_allocated_width()))
        widget.drag_get_data(ctx, target, timestamp)
        return True

    def _on_drag_data_received(
        self,
        _widget: Gtk.Widget,
        ctx: Gdk.DragContext,
        _x: int,
        _y: int,
        selection: Gtk.SelectionData,
        _info: int,
        timestamp: int,
    ) -> None:
        self._drop_in_progress = False
        self._drag_over = False
        self._hover_tools = False
        to_tools = self._drop_to_tools
        self._drop_to_tools = False

        uris = selection.get_uris() or []
        paths = _uris_to_local_paths(list(uris))
        # Always report del_=False so source file managers never delete originals.
        Gtk.drag_finish(ctx, bool(paths), False, timestamp)

        if not paths:
            self._refresh_ui()
            return

        if to_tools and any(is_convertible_path(p) for p in paths):
            emit = getattr(self.app, "emit_event", None)
            if callable(emit):
                emit("tool_files", paths)
            show_tab = getattr(self.app, "show_tab", None)
            if callable(show_tab):
                show_tab(PanelId.TOOLS)
            self._refresh_ui()
            return

        if not self._loaded or self._store_locked:
            self._ensure_loaded()
        self._take(paths)
