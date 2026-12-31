"""Event-driven watcher for Pillqube's config.toml using GLib/inotify."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable, Optional

from gi.repository import Gio, GLib

from pillqube.core.constants import CONFIG_FILE

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE_MS = 200

# (mtime_ns, size_bytes, inode) catches edits, truncations, and atomic renames.
FileSignature = tuple[int, int, int]


def _normalize_path(path: Path | str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


class Seen:
    """Tracks the last observed signature of a single config file."""

    def __init__(self, target: Path | str) -> None:
        self.file = _normalize_path(target)
        self._last: Optional[FileSignature] = self._snapshot()

    def _snapshot(self) -> Optional[FileSignature]:
        try:
            st = self.file.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def changed(self) -> bool:
        """Return True if the file was created, modified, replaced, or deleted."""
        now = self._snapshot()
        did_change = now != self._last
        self._last = now
        return did_change

    def reset(self) -> None:
        """Refresh the baseline signature without reporting a change."""
        self._last = self._snapshot()


class ConfigWatcher:
    """Watches config.toml's parent folder and debounces reload notifications.

    Uses Gio.FileMonitor (backed by inotify on Linux) inside the GLib main loop
    so no polling or dedicated worker thread is needed. Unrelated files in the
    same directory are ignored.
    """

    def __init__(
        self,
        on_change: Callable[[], None],
        config_file: Optional[Path | str] = None,
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
    ) -> None:
        self._on_change = on_change
        self.config_file = _normalize_path(
            config_file if config_file is not None else CONFIG_FILE
        )
        self._config_name = self.config_file.name
        self._debounce_ms = max(0, int(debounce_ms))
        self._seen = Seen(self.config_file)
        self._monitor: Optional[Gio.FileMonitor] = None
        self._handler_id: Optional[int] = None
        self._timer_id: Optional[int] = None

    @property
    def is_running(self) -> bool:
        return self._monitor is not None

    def start(self) -> bool:
        """Begin watching the config directory; return False if unavailable."""
        if self._monitor is not None:
            return True

        try:
            self.config_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.debug("config watch directory unavailable (%s): %s", self.config_file.parent, exc)
            return False

        self._seen.reset()

        try:
            gdir = Gio.File.new_for_path(str(self.config_file.parent))
            monitor = gdir.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
            monitor.set_rate_limit(self._debounce_ms)
            self._handler_id = monitor.connect("changed", self._on_fs_event)
            self._monitor = monitor
            return True
        except GLib.Error as exc:
            logger.debug("config watch unavailable for %s: %s", self.config_file, exc)
            return False

    def stop(self) -> None:
        """Cancel pending debounce timers and release the directory monitor."""
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        if self._monitor is not None:
            if self._handler_id is not None:
                self._monitor.disconnect(self._handler_id)
                self._handler_id = None
            self._monitor.cancel()
            self._monitor = None

    def mark_self_write(self) -> None:
        """Record the current file state after Pillqube writes config.toml itself."""
        self._seen.reset()

    def _matches_target(self, gfile: Optional[Gio.File]) -> bool:
        if gfile is None:
            return False
        path = gfile.get_path()
        return bool(path) and os.path.basename(path) == self._config_name

    def _on_fs_event(
        self,
        _monitor: Gio.FileMonitor,
        changed_file: Optional[Gio.File],
        other_file: Optional[Gio.File],
        _event_type: Gio.FileMonitorEvent,
    ) -> None:
        if not (self._matches_target(changed_file) or self._matches_target(other_file)):
            return
        if self._timer_id is None:
            self._timer_id = GLib.timeout_add(self._debounce_ms, self._flush)

    def _flush(self) -> bool:
        self._timer_id = None
        if self._seen.changed():
            try:
                self._on_change()
            except Exception:  # noqa: BLE001
                logger.exception("config change callback failed")
        return False
