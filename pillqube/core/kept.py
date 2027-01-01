"""Atomic storage helpers for small data files and background saves in Pillqube."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Prefix marking payloads protected by an optional secret-storage backend.
SEALED_PREFIX: bytes = b"sealed:"

_SealerFn = Callable[[bytes], Optional[bytes]]
_backend_lock = threading.Lock()
_seal_fn: Optional[_SealerFn] = None
_unseal_fn: Optional[_SealerFn] = None
_require_seal: bool = False


class DamagedFileError(OSError):
    """Raised when a file can be read from disk but its contents cannot be parsed."""


class SealedFileError(OSError):
    """Raised when a sealed file cannot be decrypted (keyring missing or locked)."""


def configure_sealer(
    seal: Optional[_SealerFn],
    unseal: Optional[_SealerFn],
    *,
    require_seal: bool = False,
) -> None:
    """Register optional encrypt/decrypt callbacks (for example, desktop keyring)."""
    global _seal_fn, _unseal_fn, _require_seal
    with _backend_lock:
        _seal_fn = seal
        _unseal_fn = unseal
        _require_seal = require_seal


def has_sealer() -> bool:
    """Return True when encrypt/decrypt callbacks have been configured."""
    with _backend_lock:
        return _seal_fn is not None and _unseal_fn is not None


def is_sealed_file(path: Path | str) -> bool:
    """Return True if ``path`` exists and begins with ``SEALED_PREFIX``."""
    try:
        with Path(path).open("rb") as handle:
            head = handle.read(len(SEALED_PREFIX))
        return head == SEALED_PREFIX
    except OSError:
        return False


def _get_backend() -> tuple[Optional[_SealerFn], Optional[_SealerFn], bool]:
    with _backend_lock:
        return _seal_fn, _unseal_fn, _require_seal


def _atomic_write(target: Path, data: bytes, mode: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path = target.parent / tmp_name
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(tmp_path, flags, mode)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            handle = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_plain(path: Path | str, data: bytes) -> None:
    """Atomically write unencrypted bytes (for files other tools or systems read)."""
    _atomic_write(Path(path), data, 0o644)


def write(path: Path | str, data: bytes, *, seal: Optional[bool] = None) -> None:
    """Atomically write private app data bytes with user-only (0o600) permissions.

    When ``seal=True`` (or when a mandatory sealer has been registered), the
    payload is encrypted before writing and fails rather than falling back to
    plaintext if encryption is unavailable.
    """
    seal_fn, _, require_seal = _get_backend()
    should_seal = require_seal if seal is None else seal
    if should_seal:
        if seal_fn is None:
            raise SealedFileError("encryption backend unavailable")
        protected = seal_fn(data)
        if protected is None:
            raise SealedFileError("could not encrypt data (keyring locked or unavailable)")
        payload = SEALED_PREFIX + protected
    else:
        payload = data
    _atomic_write(Path(path), payload, 0o600)


def read(path: Path | str) -> bytes:
    """Read raw bytes written by ``write`` or ``write_plain``, unsealing if needed."""
    raw = Path(path).read_bytes()
    if raw.startswith(SEALED_PREFIX):
        _, unseal_fn, _ = _get_backend()
        if unseal_fn is None:
            raise SealedFileError("sealed file cannot be decrypted (no keyring backend)")
        unsealed = unseal_fn(raw[len(SEALED_PREFIX) :])
        if unsealed is None:
            raise SealedFileError("sealed file cannot be decrypted for this user")
        return unsealed
    return raw


def is_damaged(exc: BaseException) -> bool:
    """Return True when reading succeeded but the contents could not be parsed."""
    return isinstance(exc, (DamagedFileError, json.JSONDecodeError, UnicodeDecodeError))


def is_sealed_error(exc: BaseException) -> bool:
    """Return True when decryption or encryption failed due to keyring state."""
    return isinstance(exc, SealedFileError)


def put_aside(path: Path | str) -> Path:
    """Move an unreadable or corrupt file to a sibling ``<name>.bad`` file."""
    target = Path(path)
    bad_path = target.with_name(f"{target.name}.bad")
    os.replace(target, bad_path)
    return bad_path


def try_load(
    path: Path | str,
    default_factory: Callable[[], Any] = dict,
    *,
    expected_type: Optional[type[Any]] = None,
) -> Any:
    """Load JSON from ``path``; return ``default_factory()`` if missing.

    Raises ``SealedFileError`` if a sealed file cannot be decrypted,
    ``DamagedFileError`` on corrupt UTF-8/JSON or type mismatch, and
    propagates other ``OSError`` failures without modifying the file.
    """
    target = Path(path)
    try:
        raw = read(target)
    except FileNotFoundError:
        return default_factory()

    try:
        decoded = raw.decode("utf-8")
        value = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DamagedFileError(f"damaged JSON in {target}: {exc}") from exc

    if expected_type is not None and not isinstance(value, expected_type):
        raise DamagedFileError(
            f"unexpected JSON type in {target}: got {type(value).__name__}, "
            f"expected {expected_type.__name__}"
        )
    return value


def load(
    path: Path | str,
    default_factory: Callable[[], Any] = dict,
    *,
    expected_type: Optional[type[Any]] = None,
) -> Any:
    """Load JSON from ``path``, returning a default if missing or unreadable.

    Damaged files are moved aside to ``<name>.bad`` so they are not overwritten.
    Sealed files that cannot be decrypted are left untouched without spawning
    extra copies; other read errors copy best-effort to ``<name>.bad``.
    """
    target = Path(path)
    try:
        return try_load(target, default_factory, expected_type=expected_type)
    except (OSError, ValueError) as exc:
        if is_sealed_error(exc):
            logger.warning("could not decrypt %s: %s", target, exc)
            return default_factory()
        logger.debug("reading %s failed: %s", target, exc)
        try:
            if is_damaged(exc):
                put_aside(target)
            elif target.exists():
                shutil.copy2(target, target.with_name(f"{target.name}.bad"))
        except OSError:
            pass
        return default_factory()


def save(path: Path | str, value: Any, *, seal: Optional[bool] = None) -> None:
    """Serialize ``value`` as UTF-8 JSON and save it atomically."""
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    write(path, encoded, seal=seal)


class _SaveJob:
    def __init__(self, work: Callable[[], None]) -> None:
        self.error: Optional[Exception] = None
        self.thread = threading.Thread(
            target=self._run,
            args=(work,),
            name="pillqube-save",
            daemon=True,
        )

    def _run(self, work: Callable[[], None]) -> None:
        try:
            work()
        except Exception as exc:  # noqa: BLE001
            self.error = exc

    def start(self) -> None:
        self.thread.start()

    def is_alive(self) -> bool:
        return self.thread.is_alive()

    def join(self) -> Optional[Exception]:
        self.thread.join()
        return self.error


class Saver:
    """Runs save operations one at a time off the GTK UI thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job: Optional[_SaveJob] = None

    def busy(self) -> bool:
        """Return True while the current background save is still running."""
        with self._lock:
            return self._job is not None and self._job.is_alive()

    def start(self, work: Callable[[], None]) -> Optional[Exception]:
        """Start ``work`` on a background thread after waiting for any prior save.

        Returns the previous save's exception (if any), or ``None``.
        """
        previous_error = self.wait()
        job = _SaveJob(work)
        with self._lock:
            self._job = job
        try:
            job.start()
        except Exception:
            with self._lock:
                if self._job is job:
                    self._job = None
            raise
        return previous_error

    def result(self) -> Optional[Exception]:
        """Return the last completed save's error once; ``None`` while busy."""
        if self.busy():
            return None
        return self.wait()

    def wait(self) -> Optional[Exception]:
        """Wait for the active save to finish and return its error once."""
        with self._lock:
            job = self._job
            self._job = None
        if job is None:
            return None
        return job.join()


def test_file(name: str) -> Path:
    """Return a unique temporary JSON file path for local unit tests."""
    return Path(tempfile.gettempdir()) / f"pillqube-{name}-{os.getpid()}.json"
