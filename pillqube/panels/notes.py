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
STATUS_REFRESH_S = 60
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


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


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
        self._loaded: bool = False
        self._store_locked: bool = False
        self._dirty: bool = False
        self._edit_gen: int = 0
        self._pending_dirty_gen: int = 0
        self._save_in_flight: bool = False
        self._save_due_ms: Optional[int] = None
        self._last_save_error: Optional[str] = None
        self._saved_at_ms: int = 0
        self._saver = kept.Saver()
        self._delete_armed_ms: Optional[int] = None
        self._loading_text: bool = False
        self._editor_focused: bool = False
        self._stopped: bool = False

        self._tick_timer: Optional[int] = None
        self._status_timer: Optional[int] = None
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
        .pq-note-status-err {{
            color: {DANGER.to_css()};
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
        self._placeholder.set_line_wrap(True)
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
        self._footer.pack_end(self._delete_btn, False, False, 0)

        self._card.pack_start(overlay, True, True, 0)
        self._card.pack_end(self._footer, False, False, 0)

        root.pack_start(sidebar, False, False, 0)
        root.pack_start(self._card, True, True, 0)

        self._apply_css()
        root.show_all()
        self._sync_placeholder()
        self._sync_footer()
        return root

    # --- Persistence helpers ---

    def _notes_path(self) -> Path:
        return self._file if self._file is not None else (DATA_DIR / NOTES_FILENAME)

    def _current_note(self) -> Optional[Note]:
        if 0 <= self._open < len(self._notes):
            return self._notes[self._open]
        return None

    def _non_blank_count(self) -> int:
        return sum(1 for note in self._notes if not note.is_blank())

    def _load_notes(self) -> None:
        path = self._notes_path()
        try:
            raw = kept.try_load(path, list, expected_type=list)
        except kept.SealedFileError as exc:
            logger.warning("notes.json is sealed and locked: %s", exc)
            self._store_locked = True
            self._loaded = False
            self._notes = []
            self._open = 0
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
            self._notes = []
            self._open = 0
            return

        self._store_locked = False
        self._loaded = True
        self._notes = _parse_notes_list(raw)
        self._open = 0
        self._saved_at_ms = self._notes[0].at_ms if self._notes else 0

    def _load_open_into_buffer(self) -> None:
        if self._widget is None:
            return
        note = self._current_note()
        self._loading_text = True
        try:
            self._buffer.set_text(note.text if (note is not None and not self._store_locked) else "")
            self._buffer.place_cursor(self._buffer.get_start_iter())
            self._text_view.set_editable(not self._store_locked)
            self._text_view.set_cursor_visible(not self._store_locked)
        finally:
            self._loading_text = False

    def _prune_blanks_except_open(self) -> None:
        if not self._notes:
            self._open = 0
            return
        new_notes: list[Note] = []
        new_open = 0
        for idx, note in enumerate(self._notes):
            if idx == self._open:
                new_open = len(new_notes)
                new_notes.append(note)
            elif not note.is_blank():
                new_notes.append(note)
        self._notes = new_notes
        self._open = new_open

    def _check_saver_done(self) -> None:
        if not self._save_in_flight or self._saver.busy():
            return
        err = self._saver.result()
        self._save_in_flight = False
        if err is not None:
            self._dirty = True
            if kept.is_sealed_error(err):
                self._last_save_error = "Keyring locked — not saved"
                self._save_due_ms = None
            else:
                logger.debug("notes background save failed: %s", err)
                self._last_save_error = "Couldn't save notes"
                self._save_due_ms = None
            return

        self._last_save_error = None
        self._saved_at_ms = _now_unix_ms()
        if self._edit_gen == self._pending_dirty_gen:
            self._dirty = False

    def _save_now(self, *, block: bool = False) -> None:
        if self._store_locked:
            return
        if block:
            prior_err = self._saver.wait()
            self._save_in_flight = False
            if prior_err is not None:
                logger.debug("prior notes save failed: %s", prior_err)
                self._dirty = True
            elif self._edit_gen == self._pending_dirty_gen:
                self._dirty = False
            if not self._dirty:
                return
            path = self._notes_path()
            payload = [n.to_dict() for n in tidied(self._notes)]
            use_seal = kept.has_sealer() or kept.is_sealed_file(path)
            try:
                kept.save(path, payload, seal=use_seal)
                self._dirty = False
                self._last_save_error = None
                self._saved_at_ms = _now_unix_ms()
                self._save_due_ms = None
            except kept.SealedFileError as exc:
                logger.warning("notes save skipped (keyring locked): %s", exc)
                self._last_save_error = "Keyring locked — not saved"
            except Exception as exc:  # noqa: BLE001
                logger.debug("notes save failed: %s", exc)
                self._last_save_error = "Couldn't save notes"
            return

        self._check_saver_done()
        if not self._dirty or self._saver.busy():
            if self._saver.busy():
                self._ensure_tick_timer()
            return

        path = self._notes_path()
        payload = [n.to_dict() for n in tidied(self._notes)]
        use_seal = kept.has_sealer() or kept.is_sealed_file(path)
        self._pending_dirty_gen = self._edit_gen
        self._save_due_ms = None
        self._save_in_flight = True

        def _write_job() -> None:
            kept.save(path, payload, seal=use_seal)

        try:
            self._saver.start(_write_job)
        except Exception as exc:  # noqa: BLE001
            self._save_in_flight = False
            logger.debug("could not start notes save thread: %s", exc)
            self._last_save_error = "Couldn't save notes"
            return
        self._ensure_tick_timer()

    def _schedule_save(self) -> None:
        if self._store_locked or self._stopped:
            return
        self._save_due_ms = _tick_ms() + SAVE_DELAY_MS
        self._ensure_tick_timer()

    # --- UI sync helpers ---

    def _sync_placeholder(self) -> None:
        if self._widget is None:
            return
        if self._store_locked:
            self._placeholder.set_text("Notes are locked — unlock your keyring and reopen this tab")
            self._placeholder.show()
            return
        self._placeholder.set_text("Write something down…")
        if self._buffer.get_char_count() == 0:
            self._placeholder.show()
        else:
            self._placeholder.hide()

    def _sync_new_button(self) -> None:
        if self._widget is None:
            return
        at_limit = self._non_blank_count() >= MAX_NOTES
        enabled = (not self._store_locked) and (not at_limit)
        self._new_btn.set_sensitive(enabled)
        if self._store_locked:
            self._new_lbl.set_text("Locked")
            self._new_btn.set_tooltip_text("Unlock your keyring to edit notes")
        elif at_limit:
            self._new_lbl.set_text(f"Limit ({MAX_NOTES})")
            self._new_btn.set_tooltip_text("Delete a note to add a new one")
        else:
            self._new_lbl.set_text("New note")
            self._new_btn.set_tooltip_text("Create a new note (Ctrl+N)")

    def _sync_footer(self) -> None:
        if self._widget is None:
            return
        note = self._current_note()
        has_note = note is not None and not note.is_blank()

        status_text = ""
        is_error = False
        if self._store_locked:
            status_text = "Keyring locked"
            is_error = True
        elif self._last_save_error:
            status_text = self._last_save_error
            is_error = True
        elif self._save_in_flight or self._dirty:
            status_text = "Saving…"
        elif has_note and note is not None:
            ref_ms = self._saved_at_ms or note.at_ms
            if ref_ms > 0:
                now_ms = _now_unix_ms()
                if (now_ms - ref_ms) < 60_000:
                    status_text = "Saved just now"
                else:
                    status_text = f"Saved {_relative_time(now_ms, ref_ms)} ago"

        show_delete = (not self._store_locked) and has_note
        if not status_text and not show_delete:
            self._footer.hide()
            return

        self._footer.show()
        st_ctx = self._saved_lbl.get_style_context()
        if is_error:
            st_ctx.add_class("pq-note-status-err")
        else:
            st_ctx.remove_class("pq-note-status-err")
        if status_text:
            self._saved_lbl.set_text(status_text)
            self._saved_lbl.show()
        else:
            self._saved_lbl.hide()

        if not show_delete:
            self._delete_btn.hide()
            return

        armed = _clear_confirmed(self._delete_armed_ms, _tick_ms())
        if armed != self._del_armed_shown:
            self._del_armed_shown = armed
            child = self._delete_btn.get_child()
            if child is not None:
                self._delete_btn.remove(child)
                child.destroy()
            ctx = self._delete_btn.get_style_context()
            if armed:
                ctx.remove_class("pq-note-del")
                ctx.add_class("pq-note-del-armed")
                self._delete_btn.add(Gtk.Label(label="Delete?"))
                self._delete_btn.set_tooltip_text("Click again to delete this note")
            else:
                ctx.remove_class("pq-note-del-armed")
                ctx.add_class("pq-note-del")
                icon = Gtk.Image.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
                icon.set_pixel_size(13)
                self._delete_btn.add(icon)
                self._delete_btn.set_tooltip_text("Delete note")
            self._delete_btn.show_all()
        self._delete_btn.show()

    def _refresh_list(self) -> None:
        if self._widget is None:
            return
        sig = (
            self._open,
            self._store_locked,
            tuple((n.title(), n.is_blank()) for n in self._notes),
        )
        if sig == self._list_sig:
            return
        self._list_sig = sig

        _clear_children(self._list_box)
        if self._store_locked:
            return

        for idx, note in enumerate(self._notes):
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            ctx = btn.get_style_context()
            ctx.add_class("pq-note-row")
            if idx == self._open:
                ctx.add_class("pq-note-row-active")

            lbl = Gtk.Label(label=note.title())
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_hexpand(True)
            btn.add(lbl)
            btn.connect("clicked", self._on_row_clicked, idx)
            self._list_box.pack_start(btn, False, False, 0)
        self._list_box.show_all()

    def _refresh_ui(self) -> None:
        self._sync_new_button()
        self._refresh_list()
        self._sync_placeholder()
        self._sync_footer()

    # --- Timers (run only while open and needed) ---

    def _needs_tick(self) -> bool:
        if not self._is_open or self._stopped:
            return False
        return (
            self._save_in_flight
            or (self._dirty and self._save_due_ms is not None)
            or (self._delete_armed_ms is not None)
        )

    def _ensure_tick_timer(self) -> None:
        if self._tick_timer is None and self._needs_tick():
            self._tick_timer = GLib.timeout_add(TICK_INTERVAL_MS, self._on_tick)

    def _stop_tick_timer(self) -> None:
        if self._tick_timer is not None:
            GLib.source_remove(self._tick_timer)
            self._tick_timer = None

    def _ensure_status_timer(self) -> None:
        if self._status_timer is None and self._is_open and not self._stopped:
            self._status_timer = GLib.timeout_add_seconds(STATUS_REFRESH_S, self._on_status_tick)

    def _stop_status_timer(self) -> None:
        if self._status_timer is not None:
            GLib.source_remove(self._status_timer)
            self._status_timer = None

    def _on_tick(self) -> bool:
        if self._stopped or not self._is_open:
            self._tick_timer = None
            return False

        self._check_saver_done()
        now_tick = _tick_ms()

        if self._delete_armed_ms is not None and not _clear_confirmed(
            self._delete_armed_ms, now_tick
        ):
            self._delete_armed_ms = None

        if (
            self._dirty
            and self._save_due_ms is not None
            and now_tick >= self._save_due_ms
            and not self._saver.busy()
        ):
            self._save_now(block=False)

        self._sync_footer()
        if not self._needs_tick():
            self._tick_timer = None
            return False
        return True

    def _on_status_tick(self) -> bool:
        if self._stopped or not self._is_open:
            self._status_timer = None
            return False
        self._sync_footer()
        return True

    # --- Panel lifecycle ---

    def holds_open(self) -> bool:
        return self._editor_focused or (
            self._widget is not None and self._text_view.has_focus()
        )

    def on_open(self) -> None:
        super().on_open()
        self._theme_sig = None
        self._apply_css()
        if not self._loaded or self._store_locked:
            self._load_notes()
            self._load_open_into_buffer()
        self._list_sig = None
        self._del_armed_shown = None
        self._refresh_ui()
        self._ensure_status_timer()
        self._ensure_tick_timer()

    def on_close(self) -> None:
        super().on_close()
        self._stop_tick_timer()
        self._stop_status_timer()
        self._release_editor_focus()
        self._delete_armed_ms = None
        if not self._store_locked:
            before_count = len(self._notes)
            cur = self._current_note()
            if cur is not None and cur.is_blank():
                self._notes.pop(self._open)
                self._notes = tidied(self._notes)
                self._open = 0
                self._load_open_into_buffer()
            elif len(self._notes) != before_count:
                self._notes = tidied(self._notes)
                self._open = 0
            if self._dirty:
                self._save_now(block=False)

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._apply_css()
        elif event_name == "notes_changed":
            if not self._dirty and not self._save_in_flight:
                self._load_notes()
                self._load_open_into_buffer()
                self._list_sig = None
                if self._is_open and self._widget is not None:
                    self._refresh_ui()

    def shutdown(self) -> None:
        self._stopped = True
        self._stop_tick_timer()
        self._stop_status_timer()
        if not self._store_locked:
            self._save_now(block=True)
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Helpers & event handlers ---

    def _release_editor_focus(self) -> None:
        self._editor_focused = False
        if self._widget is None:
            return
        self._card.get_style_context().remove_class("pq-note-card-active")
        toplevel = self._widget.get_toplevel()
        if isinstance(toplevel, Gtk.Window) and self._text_view.has_focus():
            toplevel.set_focus(None)

    def _on_row_clicked(self, _button: Gtk.Button, index: int) -> None:
        if self._store_locked or not (0 <= index < len(self._notes)):
            return
        if index == self._open:
            self._text_view.grab_focus()
            return
        self._delete_armed_ms = None
        if self._dirty:
            self._save_now(block=False)
        old_open = self._open
        old_blank = self._notes[old_open].is_blank() if 0 <= old_open < len(self._notes) else False
        if old_blank:
            self._notes.pop(old_open)
            if old_open < index:
                index -= 1
        self._open = max(0, min(index, len(self._notes) - 1))
        self._saved_at_ms = self._notes[self._open].at_ms if self._notes else 0
        self._load_open_into_buffer()
        self._list_sig = None
        self._refresh_ui()
        self._text_view.grab_focus()

    def _on_new_clicked(self, _button: Any) -> None:
        if self._store_locked:
            return
        cur = self._current_note()
        if cur is not None and cur.is_blank():
            self._text_view.grab_focus()
            return
        if self._non_blank_count() >= MAX_NOTES:
            self._sync_new_button()
            return
        self._delete_armed_ms = None
        if self._dirty:
            self._save_now(block=False)
        existing_blank = next((i for i, n in enumerate(self._notes) if n.is_blank()), None)
        if existing_blank is not None:
            self._open = existing_blank
        else:
            self._notes.insert(0, Note(text="", at_ms=_now_unix_ms()))
            self._open = 0
        self._saved_at_ms = 0
        self._load_open_into_buffer()
        self._list_sig = None
        self._refresh_ui()
        self._text_view.grab_focus()

    def _on_buffer_changed(self, buffer: Gtk.TextBuffer) -> None:
        if self._loading_text or self._store_locked:
            return
        start, end = buffer.get_bounds()
        text = buffer.get_text(start, end, True)
        now_ms = _now_unix_ms()

        if not self._notes:
            if not text:
                self._sync_placeholder()
                self._sync_footer()
                return
            self._notes.insert(0, Note(text=text, at_ms=now_ms))
            self._open = 0
        else:
            updated = Note(text=text, at_ms=now_ms)
            if self._open > 0 and not updated.is_blank():
                self._notes.pop(self._open)
                self._notes.insert(0, updated)
                self._open = 0
            else:
                self._notes[self._open] = updated

        self._delete_armed_ms = None
        self._edit_gen += 1
        self._dirty = True
        self._last_save_error = None
        self._schedule_save()
        self._refresh_ui()

    def _on_editor_focus_in(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._editor_focused = True
        self._card.get_style_context().add_class("pq-note-card-active")
        return False

    def _on_editor_focus_out(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._editor_focused = False
        self._card.get_style_context().remove_class("pq-note-card-active")
        if self._dirty and not self._store_locked:
            self._save_now(block=False)
        return False

    def _on_editor_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        kv = event.keyval
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if kv == Gdk.KEY_Escape:
            if self._delete_armed_ms is not None:
                self._delete_armed_ms = None
                self._sync_footer()
                return True
            self._release_editor_focus()
            return True
        if ctrl and kv in (Gdk.KEY_s, Gdk.KEY_S):
            if self._dirty and not self._store_locked:
                self._save_now(block=False)
                self._sync_footer()
            return True
        if ctrl and kv in (Gdk.KEY_n, Gdk.KEY_N):
            self._on_new_clicked(None)
            return True
        return False

    def _on_delete_clicked(self, _button: Gtk.Button) -> None:
        if self._store_locked:
            return
        cur = self._current_note()
        if cur is None or cur.is_blank():
            return
        now_tick = _tick_ms()
        if not _clear_confirmed(self._delete_armed_ms, now_tick):
            self._delete_armed_ms = now_tick
            self._sync_footer()
            self._ensure_tick_timer()
            return

        self._delete_armed_ms = None
        self._notes.pop(self._open)
        self._notes = tidied(self._notes)
        self._open = 0
        self._saved_at_ms = self._notes[0].at_ms if self._notes else 0
        self._edit_gen += 1
        self._dirty = True
        self._last_save_error = None
        self._load_open_into_buffer()
        self._list_sig = None
        self._save_now(block=False)
        self._refresh_ui()
