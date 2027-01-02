"""Single-file backup and staged restore for Pillqube settings and user data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.constants import (
    APP_NAME,
    APP_SLUG,
    APP_VERSION,
    BACKUP_BEFORE_RESTORE_DIR,
    CONFIG_DIR,
    DATA_DIR,
    MAX_BACKUPS_KEPT,
    RESTORE_STAGING_FILE,
    SCREENTIME_ACTIVE_DAYS,
)

logger = logging.getLogger(__name__)

BACKUP_FORMAT = 1
MAX_BACKUP_BYTES = 20 * 1024 * 1024  # 20 MiB safety cap
BACKUP_EXTENSION = f".{APP_SLUG}"
BACKUP_ABOUT = (
    f"A {APP_NAME} backup. Anyone who has this file can read the notes, "
    "tasks and reminders in it."
)

SETTINGS_FILE = "config.toml"
NOTES_FILE = "notes.json"
TASKS_FILE = "todos.json"
REMINDERS_FILE = "reminders.json"
SCREENTIME_FILE = "screentime.json"
SCREENTIME_OLDER_FILE = "screentime-older.json"

TRACKED_FILES: tuple[str, ...] = (
    SETTINGS_FILE,
    NOTES_FILE,
    TASKS_FILE,
    REMINDERS_FILE,
)
_ENDING_WAIT_SECONDS = 10.0
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


class BackupState(str, Enum):
    IDLE = "idle"
    CHOOSING = "choosing"
    SAVED = "saved"
    READY = "ready"
    TROUBLE = "trouble"


@dataclass(frozen=True)
class Backup:
    """Validated snapshot of Pillqube settings, notes, tasks, and reminders."""

    about: str
    format: int
    version: str
    settings: str
    notes: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    reminders: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "about": self.about,
            "format": self.format,
            "version": self.version,
            "settings": self.settings,
            "notes": self.notes,
            "tasks": self.tasks,
            "reminders": self.reminders,
        }


_state_lock = threading.Lock()
_state: BackupState = BackupState.IDLE
_message: Optional[str] = None
_chosen: Optional[Backup] = None
_restarting: bool = False


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _format_summary(backup: Backup) -> str:
    return (
        f"Ready: {_plural(len(backup.notes), 'note')}, "
        f"{_plural(len(backup.tasks), 'task')}, "
        f"{_plural(len(backup.reminders), 'reminder')}"
    )


def _set_state(
    new_state: BackupState,
    message: Optional[str] = None,
    *,
    notify: Optional[Callable[[BackupState, Optional[str]], None]] = None,
) -> None:
    global _state, _message
    with _state_lock:
        _state = new_state
        _message = message
    if notify is not None:
        _dispatch_ui(lambda: notify(new_state, message))


def _set_chosen(backup: Optional[Backup]) -> Optional[Backup]:
    global _chosen
    with _state_lock:
        previous = _chosen
        _chosen = backup
        return previous


def _dispatch_ui(callback: Callable[[], None]) -> None:
    """Deliver state notifications on the GTK main loop when available."""
    try:
        from gi.repository import GLib
    except (ImportError, ValueError):
        callback()
        return

    def _invoke() -> bool:
        callback()
        return False

    GLib.idle_add(_invoke)


def state() -> tuple[BackupState, Optional[str]]:
    """Return the current backup status and optional user-facing message."""
    with _state_lock:
        return (_state, _message)


def forget() -> None:
    """Clear any staged choice or error message unless a dialog or restart is active."""
    global _state, _message, _chosen
    with _state_lock:
        if not _restarting and _state is not BackupState.CHOOSING:
            _chosen = None
            _state = BackupState.IDLE
            _message = None


def _target_path(name: str, data_dir: Path, config_dir: Path) -> Path:
    return (config_dir if name == SETTINGS_FILE else data_dir) / name


def _load_list_file(path: Path) -> list[dict[str, Any]]:
    """Read a JSON list file; missing becomes [], unreadable or corrupt raises."""
    try:
        raw = kept.read(path)
    except FileNotFoundError:
        return []
    data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError(f"{path.name} does not contain a list of entries")
    return data


def collect(
    data_dir: Path = DATA_DIR,
    config_dir: Path = CONFIG_DIR,
) -> Backup:
    """Gather current settings, notes, tasks, and reminders into a ``Backup``.

    Unreadable or corrupt files raise an error rather than being exported as empty.
    """
    settings_path = config_dir / SETTINGS_FILE
    try:
        settings_text = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        settings_text = ""

    return Backup(
        about=BACKUP_ABOUT,
        format=BACKUP_FORMAT,
        version=APP_VERSION,
        settings=settings_text,
        notes=_load_list_file(data_dir / NOTES_FILE),
        tasks=_load_list_file(data_dir / TASKS_FILE),
        reminders=_load_list_file(data_dir / REMINDERS_FILE),
    )


def parse(raw_bytes: bytes) -> Optional[Backup]:
    """Validate raw backup JSON bytes as a whole, or return ``None``."""
    try:
        decoded = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("backup parse failed: %s", exc)
        return None

    if not isinstance(decoded, dict):
        return None

    fmt = decoded.get("format")
    if isinstance(fmt, bool) or fmt != BACKUP_FORMAT:
        return None

    about = decoded.get("about")
    version = decoded.get("version")
    settings = decoded.get("settings")
    notes = decoded.get("notes")
    tasks = decoded.get("tasks")
    reminders = decoded.get("reminders")

    if not (
        isinstance(about, str)
        and isinstance(version, str)
        and isinstance(settings, str)
        and isinstance(notes, list)
        and isinstance(tasks, list)
        and isinstance(reminders, list)
        and all(isinstance(item, dict) for item in notes)
        and all(isinstance(item, dict) for item in tasks)
        and all(isinstance(item, dict) for item in reminders)
    ):
        return None

    try:
        config_mod.parse(settings)
    except config_mod.ConfigError as exc:
        logger.debug("backup config invalid: %s", exc)
        return None

    return Backup(
        about=about,
        format=BACKUP_FORMAT,
        version=version,
        settings=settings,
        notes=notes,
        tasks=tasks,
        reminders=reminders,
    )


def read_backup(file_path: Path | str) -> Optional[Backup]:
    """Read and validate a regular backup file within the size limit."""
    target = Path(file_path)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BACKUP_BYTES:
            return None
        with target.open("rb") as handle:
            raw = handle.read(MAX_BACKUP_BYTES + 1)
        if len(raw) > MAX_BACKUP_BYTES:
            return None
        return parse(raw)
    except OSError as exc:
        logger.debug("backup read failed: %s", exc)
        return None


def _numbered_dirs(folder: Path) -> list[int]:
    """Return sorted numeric snapshot directory names inside ``folder``."""
    numbers: list[int] = []
    if not folder.exists():
        return numbers
    try:
        for entry in folder.iterdir():
            if entry.is_dir() and _ASCII_DIGITS_RE.fullmatch(entry.name):
                numbers.append(int(entry.name))
    except OSError:
        pass
    numbers.sort()
    return numbers


def _copy_or_remove(source: Path, dest: Path) -> None:
    """Make ``dest`` mirror ``source``, deleting ``dest`` if ``source`` is absent."""
    if source.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
    else:
        try:
            dest.unlink()
        except FileNotFoundError:
            pass


def stage(
    backup: Backup,
    pid: int,
    data_dir: Path = DATA_DIR,
    config_dir: Path = CONFIG_DIR,
) -> Path:
    """Snapshot current files and queue ``backup`` for the next app startup."""
    before_root = data_dir / BACKUP_BEFORE_RESTORE_DIR.name
    before_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(before_root, 0o700)
    except OSError:
        pass

    existing_nums = _numbered_dirs(before_root)
    next_num = (existing_nums[-1] + 1) if existing_nums else 1
    snapshot_dir = before_root / str(next_num)
    snapshot_dir.mkdir(mode=0o700, exist_ok=False)
    try:
        os.chmod(snapshot_dir, 0o700)
    except OSError:
        pass

    for name in TRACKED_FILES:
        _copy_or_remove(_target_path(name, data_dir, config_dir), snapshot_dir / name)

    waiting_payload = {
        "pid": int(pid),
        "before": str(next_num),
        "backup": backup.to_dict(),
    }
    # Leave staging file unsealed (still 0o600) so next startup applies even if keyring is locked.
    kept.save(data_dir / RESTORE_STAGING_FILE.name, waiting_payload, seal=False)

    existing_nums.append(next_num)
    excess = len(existing_nums) - MAX_BACKUPS_KEPT
    if excess > 0:
        for old_num in existing_nums[:excess]:
            shutil.rmtree(before_root / str(old_num), ignore_errors=True)

    return snapshot_dir


def _has_older_screentime(data_dir: Path) -> bool:
    """Return True if screen time history may hold days past the active window."""
    if (data_dir / SCREENTIME_OLDER_FILE).exists():
        return True
    recent_file = data_dir / SCREENTIME_FILE
    if not recent_file.exists():
        return False
    try:
        parsed = json.loads(kept.read(recent_file).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        # Unreadable file might hold older records; keep retention safely long.
        return True

    cutoff = date.today() - timedelta(days=SCREENTIME_ACTIVE_DAYS)
    days_obj: Any = parsed.get("days") if isinstance(parsed, dict) else None
    keys_to_check = (
        days_obj.keys()
        if isinstance(days_obj, dict)
        else parsed.keys()
        if isinstance(parsed, dict)
        else ()
    )
    for key in keys_to_check:
        if isinstance(key, str) and _ISO_DATE_RE.match(key):
            try:
                if date.fromisoformat(key[:10]) < cutoff:
                    return True
            except ValueError:
                continue
    return False


def _load_current_keep(config_path: Path) -> tuple[config_mod.KeepTime, bool]:
    """Return ``(current_keep, had_error)`` from the existing ``config.toml``."""
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (config_mod.KeepTime.TWO_WEEKS, False)
    except OSError:
        return (config_mod.KeepTime.TWO_YEARS, True)

    try:
        parsed = config_mod.parse(text)
    except config_mod.ConfigError:
        return (config_mod.KeepTime.TWO_YEARS, True)
    return (parsed.screentime.keep, False)


# --- Minimal comment-preserving TOML updater + fallback serializer ---


def _scan_multiline_state(line: str, current: Optional[str]) -> Optional[str]:
    """Track whether a TOML line leaves us inside a triple-quoted string."""
    i = 0
    n = len(line)
    quote: Optional[str] = None
    while i < n:
        if current is not None:
            if current == '"""' and line[i] == "\\":
                i += 2
                continue
            if line.startswith(current, i):
                current = None
                i += 3
                continue
            i += 1
            continue
        ch = line[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "#":
            break
        if line.startswith('"""', i):
            current = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            current = "'''"
            i += 3
            continue
        if ch in ('"', "'"):
            quote = ch
        i += 1
    return current


def _split_inline_comment(value_text: str) -> tuple[str, str]:
    """Split ``value # comment`` outside quotes into ``(value, comment_suffix)``."""
    quote: Optional[str] = None
    i = 0
    while i < len(value_text):
        ch = value_text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == "#":
            return (value_text[:i].rstrip(), value_text[i:])
        i += 1
    return (value_text.rstrip(), "")


def _format_toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def _format_toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"cannot serialize non-finite float: {value!r}")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_scalar(item) for item in value) + "]"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def _dump_toml(table: dict[str, Any]) -> str:
    """Serialize a parsed TOML mapping back into valid TOML text."""
    lines: list[str] = []

    def emit_table(prefix: list[str], mapping: dict[str, Any], write_header: bool) -> None:
        scalars: list[tuple[str, Any]] = []
        subtables: list[tuple[str, dict[str, Any]]] = []
        table_arrays: list[tuple[str, list[dict[str, Any]]]] = []

        for key, val in mapping.items():
            if isinstance(val, dict):
                subtables.append((key, val))
            elif isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
                table_arrays.append((key, val))
            else:
                scalars.append((key, val))

        has_nested = bool(subtables or table_arrays)
        if write_header and (scalars or not has_nested):
            if lines:
                lines.append("")
            header = ".".join(_format_toml_key(part) for part in prefix)
            lines.append(f"[{header}]")

        for key, val in scalars:
            lines.append(f"{_format_toml_key(key)} = {_format_toml_scalar(val)}")

        for key, val in subtables:
            emit_table([*prefix, key], val, write_header=True)

        for key, items in table_arrays:
            arr_header = ".".join(_format_toml_key(part) for part in (*prefix, key))
            for entry in items:
                if lines:
                    lines.append("")
                lines.append(f"[[{arr_header}]]")
                emit_table([*prefix, key], entry, write_header=False)

    emit_table([], table, write_header=False)
    return "\n".join(lines) + ("\n" if lines else "")


def _set_toml_key(text: str, section: str, key: str, value: str) -> str:
    """Update ``[section] key = "value"`` while preserving comments and order."""
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    quoted_val = json.dumps(value, ensure_ascii=False)
    newline = "\r\n" if "\r\n" in body else "\n"

    lines = body.splitlines(keepends=True)
    out: list[str] = []
    in_multiline: Optional[str] = None
    current_section = ""
    found_section = False
    replaced = False

    dotted_re = re.compile(
        rf"^(\s*{re.escape(section)}\s*\.\s*{re.escape(key)}\s*=\s*)(.+)$"
    )
    inline_re = re.compile(
        rf"^(\s*{re.escape(section)}\s*=\s*\{{)(.*)(\}}\s*(?:#.*)?)$"
    )
    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
    key_re = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(.+)$")

    for raw_line in lines:
        ending = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else "")
        line = raw_line[: len(raw_line) - len(ending)]

        if in_multiline is not None:
            in_multiline = _scan_multiline_state(line, in_multiline)
            out.append(raw_line)
            continue

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == section and not replaced:
                out.append(f"{key} = {quoted_val}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == section:
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "" and not replaced:
            dotted = dotted_re.match(line)
            if dotted:
                _, comment = _split_inline_comment(dotted.group(2))
                sep = " " if comment else ""
                out.append(f"{dotted.group(1)}{quoted_val}{sep}{comment}{ending}")
                replaced = True
                continue
            inline = inline_re.match(line)
            if inline:
                inner = inline.group(2)
                inner_key_re = re.compile(rf"(\b{re.escape(key)}\s*=\s*)([^,}}]+)")
                if inner_key_re.search(inner):
                    updated_inner = inner_key_re.sub(
                        lambda m: f"{m.group(1)}{quoted_val}", inner, count=1
                    )
                elif inner.strip():
                    updated_inner = f"{inner.rstrip()}, {key} = {quoted_val} "
                else:
                    updated_inner = f" {key} = {quoted_val} "
                out.append(f"{inline.group(1)}{updated_inner}{inline.group(3)}{ending}")
                replaced = True
                continue

        if current_section == section and not replaced:
            km = key_re.match(line)
            if km:
                _, comment = _split_inline_comment(km.group(2))
                sep = " " if comment else ""
                out.append(f"{km.group(1)}{quoted_val}{sep}{comment}{ending}")
                replaced = True
                continue

        in_multiline = _scan_multiline_state(line, in_multiline)
        out.append(raw_line)

    if current_section == section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"{key} = {quoted_val}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[{section}]{newline}{key} = {quoted_val}{newline}")

    prefix = "\ufeff" if has_bom else ""
    return prefix + "".join(out)


def _settings_for(data_dir: Path, config_dir: Path, backup_settings: str) -> str:
    """Keep screen time retention from shrinking when restoring an older backup."""
    keep, had_mistake = _load_current_keep(config_dir / SETTINGS_FILE)
    try:
        want = config_mod.parse(backup_settings)
    except config_mod.ConfigError:
        return backup_settings

    if want.screentime.keep.days() >= keep.days():
        return backup_settings
    if had_mistake and not _has_older_screentime(data_dir):
        return backup_settings

    want.screentime.keep = keep
    candidate = _set_toml_key(backup_settings, "screentime", "keep", keep.value)
    try:
        if config_mod.parse(candidate) == want:
            return candidate
    except config_mod.ConfigError:
        pass

    # Fallback: re-serialize the parsed TOML table so no settings are dropped.
    if config_mod.tomllib is None:
        raise config_mod.ConfigError("TOML parser unavailable")
    parsed_table = config_mod.tomllib.loads(backup_settings.lstrip("\ufeff"))
    st_table = parsed_table.setdefault("screentime", {})
    if not isinstance(st_table, dict):
        parsed_table["screentime"] = {}
        st_table = parsed_table["screentime"]
    st_table["keep"] = keep.value
    return _dump_toml(parsed_table)


def _save_list_preserving_seal(target: Path, items: list[dict[str, Any]]) -> None:
    use_seal = kept.has_sealer() and kept.is_sealed_file(target)
    kept.save(target, items, seal=True if use_seal else None)


def _put(data_dir: Path, config_dir: Path, backup: Backup) -> None:
    """Write restored data files and config atomically."""
    settings_text = _settings_for(data_dir, config_dir, backup.settings)
    _save_list_preserving_seal(data_dir / NOTES_FILE, backup.notes)
    _save_list_preserving_seal(data_dir / TASKS_FILE, backup.tasks)
    _save_list_preserving_seal(data_dir / REMINDERS_FILE, backup.reminders)
    kept.write_plain(config_dir / SETTINGS_FILE, settings_text.encode("utf-8"))


def _is_pid_alive(pid: int) -> bool:
    """Return True if another live, non-zombie process matches ``pid``."""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False

    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        end_comm = stat_text.rfind(")")
        if end_comm != -1:
            fields = stat_text[end_comm + 2 :].split()
            if fields and fields[0] == "Z":
                return False
    except OSError:
        pass
    return True


def _wait_for_end(pid: int, timeout_s: float = _ENDING_WAIT_SECONDS) -> None:
    deadline = time.monotonic() + timeout_s
    while _is_pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)


def finish() -> bool:
    """Apply any staged restore at startup before panels read their data files."""
    return finish_in(DATA_DIR, CONFIG_DIR)


def finish_in(data_dir: Path, config_dir: Path) -> bool:
    """Execute a staged restore inside ``data_dir`` / ``config_dir`` if present."""
    waiting_file = data_dir / RESTORE_STAGING_FILE.name
    if not waiting_file.exists():
        return False

    done = False
    remove_waiting = True
    try:
        raw = kept.read(waiting_file)
        waiting = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(waiting, dict):
            raise ValueError("invalid restore staging format")

        pid = waiting.get("pid")
        before_name = waiting.get("before")
        backup_dict = waiting.get("backup")
        if (
            isinstance(pid, bool)
            or not isinstance(pid, int)
            or not isinstance(before_name, str)
            or not _ASCII_DIGITS_RE.fullmatch(before_name)
            or not isinstance(backup_dict, dict)
        ):
            raise ValueError("invalid restore staging fields")

        backup = parse(json.dumps(backup_dict, ensure_ascii=False).encode("utf-8"))
        if backup is None:
            raise ValueError("staged backup failed validation")

        _wait_for_end(pid)
        try:
            _put(data_dir, config_dir, backup)
            done = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("restoring backup failed, rolling back: %s", exc)
            snapshot_dir = data_dir / BACKUP_BEFORE_RESTORE_DIR.name / before_name
            if snapshot_dir.is_dir():
                for name in TRACKED_FILES:
                    try:
                        _copy_or_remove(
                            snapshot_dir / name,
                            _target_path(name, data_dir, config_dir),
                        )
                    except OSError as restore_err:
                        logger.debug("rollback failed for %s: %s", name, restore_err)
            else:
                logger.warning("rollback snapshot missing (%s); leaving current files intact", snapshot_dir)
    except kept.SealedFileError as exc:
        # Leave staged restore intact so a later unlocked startup can finish it.
        remove_waiting = False
        logger.warning("staged restore waiting for keyring unlock: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.debug("staged backup ignored: %s", exc)
    finally:
        if remove_waiting:
            try:
                waiting_file.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("could not remove staged restore file: %s", exc)
    return done


# --- GTK 3 native dialogs (run on the UI thread; file I/O runs in background) ---


def _pick_file(save: bool, parent: Any = None) -> Optional[Path]:
    """Open a GTK 3 file chooser on the main thread; return path or ``None``."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, Gtk
    except (ImportError, ValueError) as exc:
        logger.debug("GTK file dialog unavailable: %s", exc)
        return None

    if Gdk.Display.get_default() is None:
        return None

    parent_win = parent if isinstance(parent, Gtk.Window) else None
    action = Gtk.FileChooserAction.SAVE if save else Gtk.FileChooserAction.OPEN
    title = f"Save {APP_NAME} backup" if save else f"Choose {APP_NAME} backup"
    accept = "Save" if save else "Open"

    dialog = Gtk.FileChooserNative.new(title, parent_win, action, accept, "Cancel")
    file_filter = Gtk.FileFilter()
    file_filter.set_name(f"{APP_NAME} backup (*{BACKUP_EXTENSION})")
    file_filter.add_pattern(f"*{BACKUP_EXTENSION}")
    dialog.add_filter(file_filter)

    if not save:
        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")
        dialog.add_filter(all_filter)

    if save:
        dialog.set_do_overwrite_confirmation(True)
        today = date.today().isoformat()
        dialog.set_current_name(f"{APP_NAME} {today}{BACKUP_EXTENSION}")

    try:
        response = dialog.run()
        if response != Gtk.ResponseType.ACCEPT:
            return None
        chosen = dialog.get_filename()
        return Path(chosen) if chosen else None
    finally:
        dialog.destroy()


def _start_worker(work: Callable[[], None]) -> bool:
    try:
        thread = threading.Thread(target=work, name="pillqube-backup", daemon=True)
        thread.start()
        return True
    except RuntimeError as exc:
        logger.debug("backup thread failed: %s", exc)
        return False


def export(
    parent: Any = None,
    on_state: Optional[Callable[[BackupState, Optional[str]], None]] = None,
) -> None:
    """Prompt for a destination on the UI thread, then export in the background."""
    with _state_lock:
        if _restarting or _state is BackupState.CHOOSING:
            return

    _set_state(BackupState.CHOOSING, notify=on_state)
    destination = _pick_file(save=True, parent=parent)
    if destination is None:
        _set_state(BackupState.IDLE, notify=on_state)
        return
    if destination.suffix != BACKUP_EXTENSION:
        destination = destination.with_name(destination.name + BACKUP_EXTENSION)

    def _run_export() -> None:
        try:
            backup = collect(DATA_DIR, CONFIG_DIR)
            payload = json.dumps(backup.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            if len(payload) > MAX_BACKUP_BYTES:
                _set_state(
                    BackupState.TROUBLE,
                    "Backup exceeds the 20 MB limit.",
                    notify=on_state,
                )
                return
            kept.write(destination, payload, seal=False)
        except kept.SealedFileError:
            _set_state(
                BackupState.TROUBLE,
                "Unlock your keyring and try exporting again.",
                notify=on_state,
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.debug("backup export failed: %s", exc)
            _set_state(
                BackupState.TROUBLE,
                "The backup couldn't be saved.",
                notify=on_state,
            )
            return
        _set_state(BackupState.SAVED, f"Saved to {destination.name}", notify=on_state)

    if not _start_worker(_run_export):
        _set_state(BackupState.IDLE, notify=on_state)


def choose(
    parent: Any = None,
    on_state: Optional[Callable[[BackupState, Optional[str]], None]] = None,
) -> None:
    """Prompt for a backup file on the UI thread, then validate it in the background."""
    with _state_lock:
        if _restarting or _state is BackupState.CHOOSING:
            return

    _set_state(BackupState.CHOOSING, notify=on_state)
    source = _pick_file(save=False, parent=parent)
    if source is None:
        _set_state(BackupState.IDLE, notify=on_state)
        return

    def _run_validate() -> None:
        backup = read_backup(source)
        if backup is None:
            _set_chosen(None)
            _set_state(
                BackupState.TROUBLE,
                "That isn't a valid Pillqube backup (or it's over 20 MB).",
                notify=on_state,
            )
            return
        _set_chosen(backup)
        _set_state(BackupState.READY, _format_summary(backup), notify=on_state)

    if not _start_worker(_run_validate):
        _set_chosen(None)
        _set_state(BackupState.IDLE, notify=on_state)


def cancel(
    on_state: Optional[Callable[[BackupState, Optional[str]], None]] = None,
    *,
    unstage: bool = False,
) -> None:
    """Discard any chosen backup (and optionally clear a staged restore for this PID)."""
    global _state, _message, _chosen
    with _state_lock:
        if _restarting or _state is BackupState.CHOOSING:
            return
        _chosen = None
        _state = BackupState.IDLE
        _message = None

    if unstage:
        waiting_file = DATA_DIR / RESTORE_STAGING_FILE.name
        try:
            if waiting_file.is_file():
                raw = json.loads(kept.read(waiting_file).decode("utf-8"))
                if isinstance(raw, dict) and raw.get("pid") == os.getpid():
                    waiting_file.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not unstage backup: %s", exc)

    if on_state is not None:
        _dispatch_ui(lambda: on_state(BackupState.IDLE, None))


def restore(
    on_state: Optional[Callable[[BackupState, Optional[str]], None]] = None,
    on_quit: Optional[Callable[[], None]] = None,
    *,
    spawn: bool = True,
) -> bool:
    """Stage the validated backup, launch a fresh Pillqube process, and exit cleanly."""
    global _restarting
    with _state_lock:
        if _restarting or _chosen is None:
            return False
        chosen = _chosen

    try:
        stage(chosen, os.getpid(), DATA_DIR, CONFIG_DIR)
    except Exception as exc:  # noqa: BLE001
        logger.debug("backup staging failed: %s", exc)
        _set_state(
            BackupState.TROUBLE,
            "The backup couldn't be prepared for restore.",
            notify=on_state,
        )
        return False

    _set_chosen(None)
    if not spawn:
        _set_state(
            BackupState.READY,
            "Staged. Restart Pillqube to finish restoring.",
            notify=on_state,
        )
        return True

    try:
        subprocess.Popen(
            [sys.executable, "-m", "pillqube.main"],
            start_new_session=True,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.debug("could not spawn replacement Pillqube process: %s", exc)
        _set_state(
            BackupState.READY,
            "Staged. Restart Pillqube manually to finish restoring.",
            notify=on_state,
        )
        return True

    with _state_lock:
        _restarting = True
    _set_state(BackupState.READY, "Restarting to restore…", notify=on_state)

    if on_quit is not None:
        _dispatch_ui(on_quit)
    else:
        def _quit_gtk() -> None:
            try:
                from gi.repository import Gtk

                if Gtk.main_level() > 0:
                    Gtk.main_quit()
            except Exception:  # noqa: BLE001
                pass

        _dispatch_ui(_quit_gtk)
    return True
