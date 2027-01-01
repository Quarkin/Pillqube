"""Entry point for Pillqube: registers all 15 panels, sealing, preview CLI, and launches GTK 3."""

from __future__ import annotations

import fcntl
import importlib
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Optional

# Support running directly via `python3 pillqube/main.py` as well as `python3 -m pillqube.main`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import GLib, Gtk

from pillqube.app import register_panel_factory, run as run_app
from pillqube.core import sealer
from pillqube.core.constants import APP_NAME, DATA_DIR, PanelId, ensure_dirs
from pillqube.panels.base import BasePanel
from pillqube.platform.manager import PlatformManager

logger = logging.getLogger(__name__)

LOCK_FILENAME = "pillqube.lock"
LOCK_RETRY_SECONDS = 2.0
LOCK_RETRY_STEP_S = 0.05

_PANEL_SPECS: tuple[tuple[PanelId, str, str], ...] = (
    (PanelId.MUSIC, "pillqube.panels.music", "MusicPanel"),
    (PanelId.CONTROLS, "pillqube.panels.controls", "ControlsPanel"),
    (PanelId.NOTIFICATIONS, "pillqube.panels.notifications", "NotifPanel"),
    (PanelId.CLIPBOARD, "pillqube.panels.clipboard", "ClipPanel"),
    (PanelId.CALENDAR, "pillqube.panels.calendar", "CalendarPanel"),
    (PanelId.TODO, "pillqube.panels.todo", "TodoPanel"),
    (PanelId.NOTES, "pillqube.panels.notes", "NotesPanel"),
    (PanelId.SHELF, "pillqube.panels.shelf", "ShelfPanel"),
    (PanelId.TASKMGR, "pillqube.panels.taskmgr", "TaskPanel"),
    (PanelId.SCREENTIME, "pillqube.panels.screentime", "TimePanel"),
    (PanelId.TOOLS, "pillqube.panels.tools", "ToolsPanel"),
    (PanelId.WIDGETS, "pillqube.panels.widgets", "WidgetsPanel"),
    (PanelId.WALLPAPER, "pillqube.panels.wallpaper", "WallPanel"),
    (PanelId.SEARCH, "pillqube.panels.search", "SearchPanel"),
    (PanelId.AI, "pillqube.panels.ai", "AiPanel"),
)


class _UnavailablePanel(BasePanel):
    """Fallback tab shown when a single panel cannot be imported or initialized."""

    def __init__(self, app_ctx: Any, panel_id: PanelId, error_text: str) -> None:
        self.panel_id = panel_id
        self._error_text = error_text
        super().__init__(app_ctx)

    def build(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        box.set_margin_start(16)
        box.set_margin_end(16)
        title = Gtk.Label(label=f"{self.title} unavailable")
        title.get_style_context().add_class("pq-title")
        detail = Gtk.Label(label=self._error_text)
        detail.get_style_context().add_class("pq-subtext")
        detail.set_line_wrap(True)
        detail.set_justify(Gtk.Justification.CENTER)
        box.pack_start(title, False, False, 0)
        box.pack_start(detail, False, False, 0)
        return box


def _make_lazy_factory(
    panel_id: PanelId,
    module_name: str,
    class_name: str,
    platform_mgr: PlatformManager,
) -> Callable[[Any], BasePanel]:
    def _factory(app_ctx: Any) -> BasePanel:
        platform_mgr.attach_app(app_ctx)
        try:
            module = importlib.import_module(module_name)
            panel_cls = getattr(module, class_name)
            return panel_cls(app_ctx)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not load %s (%s.%s): %s",
                panel_id.value,
                module_name,
                class_name,
                exc,
            )
            return _UnavailablePanel(app_ctx, panel_id, str(exc))

    return _factory


def register_all_panels(platform_mgr: PlatformManager) -> None:
    """Register lazy factories for every built-in Pillqube panel."""
    for panel_id, module_name, class_name in _PANEL_SPECS:
        register_panel_factory(
            panel_id,
            _make_lazy_factory(panel_id, module_name, class_name, platform_mgr),
        )


def _acquire_instance_lock() -> Optional[int]:
    """Acquire a non-blocking instance lock, retrying briefly so Restart swaps cleanly."""
    ensure_dirs()
    lock_path = DATA_DIR / LOCK_FILENAME
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        logger.debug("could not open lock file %s: %s", lock_path, exc)
        return None

    deadline = time.monotonic() + LOCK_RETRY_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            except OSError:
                pass
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(LOCK_RETRY_STEP_S)
        except OSError:
            os.close(fd)
            return None


def _release_instance_lock(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _configure_logging() -> None:
    debug_on = os.environ.get("PILLQUBE_DEBUG", "").strip() in ("1", "true", "yes")
    logging.basicConfig(
        level=logging.DEBUG if debug_on else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


def _handle_cli_flags(argv: list[str]) -> Optional[int]:
    if not argv:
        return None
    flag = argv[0]
    if flag == "--preview":
        from pillqube.preview.window import main_cli

        return main_cli(argv[1:])
    if flag == "--install-nemo-action":
        from pillqube.preview import install_nemo_action, nemo_action_path

        if install_nemo_action():
            print(f"Installed Nemo action: {nemo_action_path()}")
            return 0
        print("Could not install Nemo action.", file=sys.stderr)
        return 1
    if flag == "--remove-nemo-action":
        from pillqube.preview import remove_nemo_action

        remove_nemo_action()
        print("Removed Nemo Quick Preview action.")
        return 0
    return None


def main() -> int:
    _configure_logging()
    cli_exit = _handle_cli_flags(sys.argv[1:])
    if cli_exit is not None:
        return cli_exit

    lock_fd = _acquire_instance_lock()
    if lock_fd is None:
        print(f"{APP_NAME} is already running.", file=sys.stderr)
        return 0

    sealer.install(require_seal=False)
    platform_mgr = PlatformManager()
    try:
        register_all_panels(platform_mgr)
        GLib.idle_add(lambda: (platform_mgr.start(), False)[1])
        run_app()
        return 0
    finally:
        platform_mgr.shutdown()
        _release_instance_lock(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
