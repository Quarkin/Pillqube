"""Notes panel: note list sidebar, rounded multi-line editor, and background saves."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import DATA_DIR, PanelId
from pillqube.panels.base import BasePanel

logger = logging.getLogger(__name__)

MAX_NOTES = 100
NOTES_FILENAME = "notes.json"
LIST_WIDTH_PX = 158
SAVE_DELAY_MS = 1000
TICK_INTERVAL_MS = 500
DELETE_CONFIRM_MS = 4000
DANGER = Rgba(0xFF, 0x6B, 0x62, 0xFF)


def _now_unix_ms() -> int:
    return int(time.time() * 1000)


def _tick_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _clear_confirmed(armed_ms: Optional[int], now_ms: int) -> bool:
    """Return True when delete was armed within the confirmation window."""
    return armed_ms is not None and 0 <= (now_ms - armed_ms) < DELETE_CONFIRM_MS


def _relative_time(now_ms: int, at_ms: int) -> str:
    """Format elapsed time compactly (e.g., ``5m``, ``2h``, ``3d``)."""
    elapsed_s = max(0, (now_ms - at_ms) // 1000)
    if elapsed_s < 3600:
        return f"{max(1, elapsed_s // 60)}m"
    if elapsed_s < 86_400:
        return f"{elapsed_s // 3600}h"
    return f"{elapsed_s // 86_400}d"


@dataclass(frozen=True)
class Note:
    """A single note entry persisted in ``notes.json``."""

    text: str = ""
    at_ms: int = 0

    def is_blank(self) -> bool:
        return not self.text.strip()

    def title(self) -> str:
        for line in self.text.splitlines():
            cleaned = line.strip()
            if cleaned:
                return cleaned
        return "New note"

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "at_ms": int(self.at_ms)}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[Note]:
        if not isinstance(raw, dict):
            return None
        text = raw.get("text")
        if not isinstance(text, str):
            return None
        at_raw = raw.get("at_ms", 0)
        at_ms = at_raw if (isinstance(at_raw, int) and not isinstance(at_raw, bool)) else 0
        return cls(text=text, at_ms=max(0, at_ms))


def tidied(notes: list[Note]) -> list[Note]:
    """Drop blank notes, order newest first, and enforce ``MAX_NOTES``."""
    kept_notes = [n for n in notes if not n.is_blank()]
    kept_notes.sort(key=lambda n: n.at_ms, reverse=True)
    return kept_notes[:MAX_NOTES]


def _parse_notes_list(raw: Any) -> list[Note]:
    if not isinstance(raw, list):
        return []
    parsed: list[Note] = []
    for item in raw:
        note = Note.from_dict(item)
        if note is not None:
            parsed.append(note)
    return tidied(parsed)


class NotesPanel(BasePanel):
    """GTK 3 notes tab with lazy loading, debounced background saves, and safe delete."""

    panel_id = PanelId.NOTES

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._notes: list[Note] = []
        self._open: int = 0
        self._file: Optional[Path] = None
        self._dirty: bool = False
        self._saved_at_ms: int = 0
        self._saver = kept.Saver()
        self._delete_armed_ms: Optional[int] = None
        self._loading_text: bool = False
        self._editor_focused: bool = False
        self._stopped: bool = False

        self._tick_timer: Optional[int] = None
        self._list_sig: Optional[tuple[Any, ...]] = None
        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._del_armed_shown: Optional[bool] = None

        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

    # --- Theme & CSS ---

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        card_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        card_active_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        btn_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        btn_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x28)
        row_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x14)
        danger_bg = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x33)
        danger_hover = Rgba(DANGER.r, DANGER.g, DANGER.b, 0x48)
        placeholder_col = Rgba(theme.subtext.r, theme.subtext.g, theme.subtext.b, 0xB0)

        css = f"""
        .pq-note-new {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 15px;
            padding: 5px 12px;
            font-size: 12.5px;
            font-weight: 600;
            min-height: 30px;
        }}
        .pq-note-new:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-note-new:disabled {{
            color: {theme.subtext.to_css()};
            opacity: 0.7;
        }}
        .pq-note-new-icon {{
            color: {theme.accent.to_css()};
        }}
        .pq-note-row {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 9px;
            padding: 5px 10px;
            font-size: 12.5px;
            font-weight: 400;
            min-height: 30px;
        }}
        .pq-note-row:hover {{
            background-color: {row_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-note-row-active {{
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            font-weight: 600;
        }}
        .pq-note-card {{
            background-color: {card_bg.to_css()};
            border-radius: 14px;
            padding: 10px 12px 6px 12px;
        }}
        .pq-note-card-active {{
            background-color: {card_active_bg.to_css()};
        }}
        .pq-note-editor,
        .pq-note-editor text {{
            background-color: transparent;
            color: {theme.text.to_css()};
            caret-color: {theme.accent.to_css()};
            font-size: 13.5px;
        }}
        .pq-note-placeholder {{
            color: {placeholder_col.to_css()};
            font-size: 13.5px;
        }}
        .pq-note-status {{
            color: {theme.subtext.to_css()};
            font-size: 11px;
        }}
        .pq-note-del {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 11px;
            min-width: 24px;
            min-height: 22px;
            padding: 0 4px;
        }}
        .pq-note-del:hover {{
            background-color: {row_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-note-del-armed {{
            background-image: none;
            background-color: {danger_bg.to_css()};
            color: {DANGER.to_css()};
            border: none;
            border-radius: 11px;
            font-size: 11px;
            font-weight: 600;
            min-height: 22px;
            padding: 0 10px;
        }}
        .pq-note-del-armed:hover {{
            background-color: {danger_hover.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("notes CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        # Left column: New note button + scrollable list of notes
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sidebar.set_size_request(LIST_WIDTH_PX, -1)
        sidebar.set_hexpand(False)

        self._new_btn = Gtk.Button()
        self._new_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._new_btn.set_focus_on_click(False)
        self._new_btn.get_style_context().add_class("pq-note-new")
        new_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        new_icon = Gtk.Image.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
        new_icon.get_style_context().add_class("pq-note-new-icon")
        self._new_lbl = Gtk.Label(label="New note")
        self._new_lbl.set_xalign(0.0)
        self._new_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        new_inner.pack_start(new_icon, False, False, 0)
        new_inner.pack_start(self._new_lbl, True, True, 0)
        self._new_btn.add(new_inner)
        self._new_btn.connect("clicked", self._on_new_clicked)

        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._list_scroll = Gtk.ScrolledWindow()
        self._list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list_scroll.set_overlay_scrolling(True)
        self._list_scroll.add(self._list_box)

        sidebar.pack_start(self._new_btn, False, False, 0)
        sidebar.pack_start(self._list_scroll, True, True, 0)

        # Right column: rounded editor card + status/delete footer
        self._card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._card.get_style_context().add_class("pq-note-card")
        self._card.set_hexpand(True)

        self._buffer = Gtk.TextBuffer()
        self._buffer.connect("changed", self._on_buffer_changed)

        self._text_view = Gtk.TextView(buffer=self._buffer)
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._text_view.set_accepts_tab(True)
        self._text_view.set_left_margin(0)
        self._text_view.set_right_margin(0)
        self._text_view.set_top_margin(0)
        self._text_view.set_bottom_margin(0)
        self._text_view.get_style_context().add_class("pq-note-editor")
        self._text_view.connect("focus-in-event", self._on_editor_focus_in)
        self._text_view.connect("focus-out-event", self._on_editor_focus_out)
        self._text_view.connect("key-press-event", self._on_editor_key_press)

        editor_scroll = Gtk.ScrolledWindow()
        editor_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        editor_scroll.set_overlay_scrolling(True)
        editor_scroll.add(self._text_view)

        self._placeholder = Gtk.Label(label="Write something down…")
        self._placeholder.get_style_context().add_class("pq-note-placeholder")
        self._placeholder.set_halign(Gtk.Align.START)
        self._placeholder.set_valign(Gtk.Align.START)
        self._placeholder.set_no_show_all(True)

        overlay = Gtk.Overlay()
        overlay.add(editor_scroll)
        overlay.add_overlay(self._placeholder)
        overlay.set_overlay_pass_through(self._placeholder, True)

        self._footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._footer.set_size_request(-1, 22)
        self._footer.set_no_show_all(True)

        self._saved_lbl = Gtk.Label()
        self._saved_lbl.get_style_context().add_class("pq-note-status")
        self._saved_lbl.set_xalign(0.0)
        self._saved_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self._delete_btn = Gtk.Button()
        self._delete_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._delete_btn.set_focus_on_click(False)
        self._delete_btn.connect("clicked", self._on_delete_clicked)

        self._footer.pack_start(self._saved_lbl, True, True, 0)
        self._footer.pack_end(self._delete_btn, False, False, 0
