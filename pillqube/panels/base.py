"""Base panel lifecycle and background worker helpers for Pillqube."""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from pillqube.core.constants import PANEL_META, PanelId


def run_background(
    work: Callable[[], Any],
    on_done: Optional[Callable[[Any, Optional[Exception]], None]] = None,
) -> threading.Thread:
    """Run slow work off the GTK UI thread and return results via GLib.idle_add."""

    def _worker() -> None:
        result = None
        err: Optional[Exception] = None
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001
            err = exc
        if on_done is not None:
            def _deliver() -> bool:
                on_done(result, err)
                return False

            GLib.idle_add(_deliver)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return thread


class BasePanel:
    """Interface implemented by every Pillqube island tab.

    Tabs stay cheap while closed: start polling or watchers in ``on_open`` and
    stop them in ``on_close``. Only background services that must run while
    collapsed (active reminders, optional screen time) should run outside
    open/close, and they must stop cleanly in ``shutdown``.
    """

    panel_id: PanelId

    def __init__(self, app_ctx: Any) -> None:
        self.app = app_ctx
        self._widget: Optional[Gtk.Widget] = None
        self._is_open = False
        title, icon_name = PANEL_META[self.panel_id]
        self.title = title
        self.icon_name = icon_name

    @property
    def is_open(self) -> bool:
        return self._is_open

    def get_widget(self) -> Gtk.Widget:
        """Create the tab widget lazily on first view."""
        if self._widget is None:
            self._widget = self.build()
        return self._widget

    def build(self) -> Gtk.Widget:
        """Build and return the root GTK widget for this tab."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        label = Gtk.Label(label=f"{self.title} (coming soon)")
        box.pack_start(label, True, True, 12)
        return box

    def on_open(self) -> None:
        """Called when the tab becomes visible."""
        self._is_open = True

    def on_close(self) -> None:
        """Called when the tab or island closes; stop polling and heavy work."""
        self._is_open = False

    def on_event(self, event_name: str, payload: Any = None) -> None:
        """Handle events delivered on the GTK UI thread."""

    def on_action(self, action_name: str, payload: Any = None) -> None:
        """Handle actions triggered by the shell or another panel."""

    def holds_open(self) -> bool:
        """Return True while keyboard input or a popup must keep the island open."""
        return False

    def on_rest(self) -> None:
        """Called after the island stays closed for REST_DELAY_SECONDS."""

    def shutdown(self) -> None:
        """Release timers or background workers during app exit."""
        if self._is_open:
            self.on_close()
