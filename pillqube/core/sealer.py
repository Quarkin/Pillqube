"""Desktop keyring (Secret Service / GNOME Keyring) + AES-256-GCM sealing for Pillqube."""

from __future__ import annotations

import base64
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
from typing import Optional

from pillqube.core import kept

logger = logging.getLogger(__name__)

try:
    import gi

    gi.require_version("Secret", "1")
    from gi.repository import GLib, Secret

    _HAS_SECRET = True
except (ImportError, ValueError):
    GLib = None  # type: ignore[assignment]
    Secret = None  # type: ignore[assignment]
    _HAS_SECRET = False

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _HAS_AESGCM = True
except ImportError:
    AESGCM = None  # type: ignore[assignment]
    _HAS_AESGCM = False

KEYRING_SCHEMA_NAME = "io.github.quarkin.pillqube.seal"
KEYRING_APP = "pillqube"
KEYRING_PURPOSE = "local-seal"
KEYRING_LABEL = "Pillqube local encryption key"

SEAL_VERSION_PREFIX = b"v1:"
KEY_BYTES = 32
NONCE_BYTES = 12
GCM_TAG_BYTES = 16
AAD = b"pillqube-seal-v1"
_SECRET_TOOL_TIMEOUT_S = 5.0


def has_keyring_backend() -> bool:
    """Return True if libsecret or the ``secret-tool`` CLI is present."""
    return _HAS_SECRET or (shutil.which("secret-tool") is not None)


def is_available() -> bool:
    """Return True when both AES-256-GCM and a Secret Service backend exist."""
    return _HAS_AESGCM and has_keyring_backend()


def missing_packages_hint() -> list[str]:
    """Return Debian/Ubuntu/Mint package names needed for full sealing support."""
    missing: list[str] = []
    if not _HAS_AESGCM:
        missing.append("python3-cryptography")
    if not has_keyring_backend():
        missing.append("gir1.2-secret-1")
    return missing


def _make_schema() -> object:
    assert Secret is not None
    return Secret.Schema.new(
        KEYRING_SCHEMA_NAME,
        Secret.SchemaFlags.NONE,
        {
            "app": Secret.SchemaAttributeType.STRING,
            "purpose": Secret.SchemaAttributeType.STRING,
        },
    )


def _decode_key(raw_b64: str) -> Optional[bytes]:
    try:
        decoded = base64.b64decode(raw_b64.strip().encode("ascii"), validate=True)
    except Exception:  # noqa: BLE001
        return None
    if len(decoded) != KEY_BYTES:
        return None
    return decoded


def _lookup_key() -> tuple[Optional[bytes], bool]:
    """Return ``(key_bytes_or_none, service_ok)``.

    ``service_ok`` is True only when the keyring answered cleanly (either
    returning a valid key or confirming that no key exists yet). Returning
    False prevents ever overwriting an existing locked key.
    """
    if _HAS_SECRET and Secret is not None:
        try:
            schema = _make_schema()
            raw = Secret.password_lookup_sync(
                schema,
                {"app": KEYRING_APP, "purpose": KEYRING_PURPOSE},
                None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("libsecret lookup failed: %s", exc)
            return (None, False)
        if raw is None:
            return (None, True)
        key = _decode_key(str(raw))
        if key is None:
            logger.warning("stored Pillqube keyring item had unexpected format; refusing to overwrite")
            return (None, False)
        return (key, True)

    tool = shutil.which("secret-tool")
    if tool is None or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return (None, False)
    try:
        proc = subprocess.run(
            [tool, "lookup", "app", KEYRING_APP, "purpose", KEYRING_PURPOSE],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SECRET_TOOL_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("secret-tool lookup failed: %s", exc)
        return (None, False)

    if proc.returncode == 0 and proc.stdout.strip():
        key = _decode_key(proc.stdout)
        if key is None:
            logger.warning("stored secret-tool key had unexpected format; refusing to overwrite")
            return (None, False)
        return (key, True)
    # Exit code 1 with empty stderr indicates "no matching item".
    if proc.returncode == 1 and not proc.stderr.strip():
        return (None, True)
    return (None, False)


def _store_key(key: bytes) -> bool:
    encoded = base64.b64encode(key).decode("ascii")
    if _HAS_SECRET and Secret is not None:
        try:
            schema = _make_schema()
            ok = bool(
                Secret.password_store_sync(
                    schema,
                    {"app": KEYRING_APP, "purpose": KEYRING_PURPOSE},
                    Secret.COLLECTION_DEFAULT,
                    KEYRING_LABEL,
                    encoded,
                    None,
                )
            )
            return ok
        except Exception as exc:  # noqa: BLE001
            logger.debug("libsecret store failed: %s", exc)
            return False

    tool = shutil.which("secret-tool")
    if tool is None or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False
    try:
        proc = subprocess.run(
            [
                tool,
                "store",
                f"--label={KEYRING_LABEL}",
                "app",
                KEYRING_APP,
                "purpose",
                KEYRING_PURPOSE,
            ],
            input=encoded + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SECRET_TOOL_TIMEOUT_S,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("secret-tool store failed: %s", exc)
        return False


class KeyringSealer:
    """Lazy, thread-safe AES-256-GCM sealer backed by the desktop keyring."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached_key: Optional[bytes] = None

    def clear_cache(self) -> None:
        with self._lock:
            self._cached_key = None

    def _get_key(self, *, create: bool) -> Optional[bytes]:
        with self._lock:
            if self._cached_key is not None:
                return self._cached_key
            key, service_ok = _lookup_key()
            if key is not None:
                self._cached_key = key
                return key
            if not service_ok or not create:
                return None
            new_key = secrets.token_bytes(KEY_BYTES)
            if not _store_key(new_key):
                return None
            self._cached_key = new_key
            return new_key

    def seal(self, plaintext: bytes) -> Optional[bytes]:
        if not _HAS_AESGCM or AESGCM is None or not isinstance(plaintext, (bytes, bytearray)):
            return None
        key = self._get_key(create=True)
        if key is None:
            return None
        try:
            nonce = secrets.token_bytes(NONCE_BYTES)
            ct = AESGCM(key).encrypt(nonce, bytes(plaintext), AAD)
            return SEAL_VERSION_PREFIX + nonce + ct
        except Exception as exc:  # noqa: BLE001
            logger.debug("sealing payload failed: %s", exc)
            return None

    def unseal(self, blob: bytes) -> Optional[bytes]:
        if not _HAS_AESGCM or AESGCM is None or not isinstance(blob, (bytes, bytearray)):
            return None
        raw = bytes(blob)
        if not raw.startswith(SEAL_VERSION_PREFIX):
            return None
        body = raw[len(SEAL_VERSION_PREFIX) :]
        if len(body) <= NONCE_BYTES + GCM_TAG_BYTES:
            return None
        key = self._get_key(create=False)
        if key is None:
            return None
        nonce = body[:NONCE_BYTES]
        ct = body[NONCE_BYTES:]
        try:
            return AESGCM(key).decrypt(nonce, ct, AAD)
        except Exception as exc:  # noqa: BLE001
            logger.debug("unsealing payload failed: %s", exc)
            return None


_DEFAULT_SEALER = KeyringSealer()


def install(*, require_seal: bool = False) -> bool:
    """Register the keyring sealer with ``kept`` without querying D-Bus yet.

    Returns True when both crypto and keyring dependencies are installed.
    """
    if not is_available():
        missing = missing_packages_hint()
        logger.debug(
            "keyring sealing unavailable; install %s to enable",
            " ".join(missing) if missing else "required packages",
        )
        kept.configure_sealer(None, None, require_seal=False)
        return False

    kept.configure_sealer(
        _DEFAULT_SEALER.seal,
        _DEFAULT_SEALER.unseal,
        require_seal=require_seal,
    )
    logger.debug("keyring sealer configured (require_seal=%s)", require_seal)
    return True


def seal_file_if_plain(path: Path | str) -> bool:
    """Upgrade an existing plaintext private file to sealed storage in place."""
    if not is_available():
        return False
    target = Path(path)
    if not target.is_file():
        return False
    try:
        raw = target.read_bytes()
        if raw.startswith(kept.SEALED_PREFIX):
            return True
        kept.write(target, raw, seal=True)
        return True
    except OSError as exc:
        logger.debug("could not seal %s: %s", target, exc)
        return False
