"""Subscribed .ics calendar feed storage, keyring sealing, safe cached fetcher, and range expansion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import ipaddress
import logging
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request
import uuid

from gi.repository import GLib

from pillqube.core import kept
from pillqube.core.config import Rgba
from pillqube.core.constants import APP_NAME, APP_VERSION, DATA_DIR
from pillqube.panels import cal_ics
from pillqube.panels.cal_ics import CalendarEvent, IcsCalendar

logger = logging.getLogger(__name__)

FEEDS_FILENAME = "calendars.json"
FEEDS_CACHE_DIRNAME = "feeds"
MAX_FEEDS = 25
MAX_FEED_BYTES = 4 * 1024 * 1024  # 4 MiB download cap
FETCH_TIMEOUT_S = 10.0
REFRESH_INTERVAL_S = 1800  # 30 minutes
_SAFE_ID_RE = re.compile(r"^[a-f0-9]{8,16}$")

FEED_PALETTE: tuple[str, ...] = (
    "#2BE4EA",  # Cyan
    "#FF9F0A",  # Amber
    "#34C759",  # Green
    "#BF5AF2",  # Violet
    "#FF6482",  # Coral
    "#64D2FF",  # Sky
    "#FFD60A",  # Gold
    "#8E8E93",  # Slate
)


def normalize_feed_source(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Normalize a user-supplied ``https://``, ``webcal://``, ``http://``, or local ``.ics`` path."""
    cleaned = raw.strip()
    if not cleaned or any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        return (None, "Enter a valid .ics URL or file path")

    if cleaned.lower().startswith("webcal://"):
        cleaned = "https://" + cleaned[9:]
    elif cleaned.lower().startswith("webcals://"):
        cleaned = "https://" + cleaned[10:]

    if cleaned.startswith("/") or cleaned.startswith("~/"):
        path = Path(cleaned).expanduser()
        return (path.as_uri(), None)

    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            return (None, "Only local file:// paths are allowed")
        return (cleaned, None)
    if scheme in ("http", "https"):
        if not parsed.netloc or not parsed.hostname:
            return (None, "Enter a full URL including hostname")
        if _is_blocked_host(parsed.hostname):
            return (None, "That host address isn't allowed")
        return (cleaned, None)
    return (None, "Use https://, webcal://, http://, or a local .ics file")


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or str(ip_obj) == "169.254.169.254"
    )


def _is_blocked_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if host in ("metadata.google.internal", "metadata"):
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return _is_blocked_ip(ip_obj)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        # Let urlopen report DNS errors naturally rather than falsely blocking offline.
        return False
    for _fam, _type, _proto, _canon, sockaddr in infos:
        raw_ip = sockaddr[0]
        try:
            if _is_blocked_ip(ipaddress.ip_address(raw_ip)):
                return True
        except ValueError:
            continue
    return False


def redact_url(url: str) -> str:
    """Return a log/UI-safe description without leaking private URL query tokens."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        local = urllib.request.url2pathname(parsed.path)
        return Path(local).name or "local .ics"
    host = parsed.hostname or ""
    return f"{parsed.scheme}://{host}/…" if host else "calendar feed"


def _parse_colour(hex_str: str) -> Rgba:
    try:
        return Rgba.parse(hex_str)
    except Exception:  # noqa: BLE001
        return Rgba(0x2B, 0xE4, 0xEA, 0xFF)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise urllib.error.HTTPError(newurl, code, "Blocked redirect scheme", headers, fp)
        if _is_blocked_host(parsed.hostname):
            raise urllib.error.HTTPError(newurl, code, "Blocked redirect host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


@dataclass
class FeedConfig:
    """Persisted subscription entry in ``calendars.json``."""

    id: str
    name: str
    url: str
    color: str = FEED_PALETTE[0]
    enabled: bool = True
    etag: str = ""
    last_modified: str = ""
    last_sync: int = 0
    last_error: str = ""

    def rgba(self) -> Rgba:
        return _parse_colour(self.color)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "color": self.color,
            "enabled": bool(self.enabled),
            "etag": self.etag,
            "last_modified": self.last_modified,
            "last_sync": int(self.last_sync),
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional[FeedConfig]:
        if not isinstance(raw, dict):
            return None
        fid = raw.get("id")
        url = raw.get("url")
        if not isinstance(fid, str) or not _SAFE_ID_RE.fullmatch(fid):
            return None
        if not isinstance(url, str) or not url.strip():
            return None
        name = raw.get("name", "")
        color = raw.get("color", FEED_PALETTE[0])
        enabled = raw.get("enabled", True)
        etag = raw.get("etag", "")
        last_mod = raw.get("last_modified", "")
        last_sync = raw.get("last_sync", 0)
        last_err = raw.get("last_error", "")
        return cls(
            id=fid,
            name=name.strip() if isinstance(name, str) else "",
            url=url.strip(),
            color=color if isinstance(color, str) else FEED_PALETTE[0],
            enabled=bool(enabled) if isinstance(enabled, bool) else True,
            etag=etag if isinstance(etag, str) else "",
            last_modified=last_mod if isinstance(last_mod, str) else "",
            last_sync=(
                int(last_sync)
                if isinstance(last_sync, int) and not isinstance(last_sync, bool)
                else 0
            ),
            last_error=last_err if isinstance(last_err, str) else "",
        )


def _fetch_feed_bytes(feed: FeedConfig) -> tuple[str, Optional[bytes], str, str, str]:
    """Fetch a feed URL or local `.ics` file.

    Returns ``(status, data_or_none, etag, last_modified, error_message)`` where
    ``status`` is ``"ok"``, ``"not_modified"``, or ``"error"``.
    """
    parsed = urllib.parse.urlparse(feed.url)
    if parsed.scheme.lower() == "file":
        if parsed.netloc not in ("", "localhost"):
            return ("error", None, feed.etag, feed.last_modified, "Invalid file path")
        local_path = Path(urllib.request.url2pathname(parsed.path))
        if not local_path.is_file():
            return ("error", None, feed.etag, feed.last_modified, "File not found")
        try:
            with local_path.open("rb") as handle:
                raw = handle.read(MAX_FEED_BYTES + 1)
        except OSError:
            return ("error", None, feed.etag, feed.last_modified, "Could not read file")
        if len(raw) > MAX_FEED_BYTES:
            return ("error", None, feed.etag, feed.last_modified, "Calendar file exceeds 4 MiB")
        return ("ok", raw, "", "", "")

    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ("error", None, feed.etag, feed.last_modified, "Unsupported URL scheme")
    if _is_blocked_host(parsed.hostname):
        return ("error", None, feed.etag, feed.last_modified, "Host address isn't allowed")

    headers = {
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        "Accept": "text/calendar, text/plain;q=0.8, */*;q=0.1",
    }
    if feed.etag:
        headers["If-None-Match"] = feed.etag
    if feed.last_modified:
        headers["If-Modified-Since"] = feed.last_modified

    req = urllib.request.Request(feed.url, headers=headers, method="GET")
    try:
        with _OPENER.open(req, timeout=FETCH_TIMEOUT_S) as resp:
            raw = resp.read(MAX_FEED_BYTES + 1)
            new_etag = str(resp.headers.get("ETag", "") or "")
            new_lm = str(resp.headers.get("Last-Modified", "") or "")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return ("not_modified", None, feed.etag, feed.last_modified, "")
        return ("error", None, feed.etag, feed.last_modified, f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError):
        return ("error", None, feed.etag, feed.last_modified, "Couldn't reach server")

    if len(raw) > MAX_FEED_BYTES:
        return ("error", None, feed.etag, feed.last_modified, "Calendar exceeds 4 MiB")
    return ("ok", raw, new_etag, new_lm, "")


def format_last_sync(epoch_s: int) -> str:
    if epoch_s <= 0:
        return "Not synced yet"
    dt = datetime.fromtimestamp(epoch_s)
    age_s = max(0, int(time.time()) - epoch_s)
    if age_s < 60:
        return "Synced just now"
    if age_s < 3600:
        return f"Synced {age_s // 60}m ago"
    if dt.date() == date.today():
        return f"Synced {dt.strftime('%H:%M')}"
    return f"Synced {dt.day} {dt.strftime('%b')}"


class FeedManager:
    """Manages subscribed `.ics` feeds, sealed disk cache, background refresh, and display timezone."""

    def __init__(
        self,
        on_updated: Callable[[], None],
        store_path: Optional[Path] = None,
        cache_dir: Optional[Path] = None,
    ) -> None:
        self._on_updated = on_updated
        self._store_path = store_path or (DATA_DIR / FEEDS_FILENAME)
        self._cache_dir = cache_dir or (DATA_DIR / FEEDS_CACHE_DIRNAME)

        self._lock = threading.Lock()
        self._feeds: list[FeedConfig] = []
        self._timezone: str = ""
        self._store_locked: bool = False
        self._parsed: dict[str, IcsCalendar] = {}
        self._range_cache_key: Optional[tuple[Any, ...]] = None
        self._range_cache: dict[date, list[CalendarEvent]] = {}
        self._cache_version = 0

        self._refresh_lock = threading.Lock()
        self._refreshing = False
        self._timer_id: Optional[int] = None
        self._stopped = False

        self._load_store()
        if not self._store_locked:
            self._load_cached_calendars()
        self._arm_timer()

        # Refresh stale enabled feeds once shortly after startup.
        if not self._store_locked and self._has_stale_enabled_feeds():
            GLib.timeout_add_seconds(3, self._startup_refresh)

    def _startup_refresh(self) -> bool:
        if not self._stopped:
            self.refresh_all(force=False)
        return False

    def _cache_path(self, feed_id: str) -> Optional[Path]:
        if not _SAFE_ID_RE.fullmatch(feed_id):
            return None
        return self._cache_dir / f"{feed_id}.ics"

    def _parse_store_dict(self, raw: dict[str, Any]) -> tuple[str, list[FeedConfig]]:
        tz_out = ""
        tz_val = raw.get("timezone", "")
        if isinstance(tz_val, str) and cal_ics.is_valid_tz_name(tz_val):
            tz_out = tz_val.strip()
        loaded: list[FeedConfig] = []
        raw_feeds = raw.get("feeds", [])
        if isinstance(raw_feeds, list):
            seen_ids: set[str] = set()
            for entry in raw_feeds:
                fc = FeedConfig.from_dict(entry)
                if fc is None or fc.id in seen_ids:
                    continue
                seen_ids.add(fc.id)
                loaded.append(fc)
                if len(loaded) >= MAX_FEEDS:
                    break
        return (tz_out, loaded)

    def _load_store(self) -> None:
        try:
            raw = kept.try_load(self._store_path, dict, expected_type=dict)
        except kept.SealedFileError as exc:
            logger.warning("calendars.json is sealed and locked: %s", exc)
            with self._lock:
                self._store_locked = True
            return
        except (OSError, ValueError) as exc:
            logger.debug("reading %s failed: %s", self._store_path, exc)
            if kept.is_damaged(exc):
                try:
                    kept.put_aside(self._store_path)
                except OSError:
                    pass
            with self._lock:
                self._store_locked = False
            return

        tz_name, feeds = self._parse_store_dict(raw)
        with self._lock:
            self._timezone = tz_name
            self._feeds = feeds
            self._store_locked = False

    def _try_unlock_store(self) -> bool:
        """Retry reading a previously locked ``calendars.json``."""
        with self._lock:
            if not self._store_locked:
                return True
        self._load_store()
        with self._lock:
            unlocked = not self._store_locked
        if unlocked:
            self._load_cached_calendars()
            self._arm_timer()
        return unlocked

    def _save_store(self) -> bool:
        with self._lock:
            if self._store_locked:
                return False
            payload = {
                "timezone": self._timezone,
                "feeds": [fc.to_dict() for fc in self._feeds],
            }
        # Never downgrade an already-sealed calendars.json to plaintext.
        use_seal = kept.has_sealer() or kept.is_sealed_file(self._store_path)
        try:
            kept.save(self._store_path, payload, seal=use_seal)
            return True
        except kept.SealedFileError as exc:
            logger.warning("could not save sealed calendars.json: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not save calendars.json: %s", exc)
            return False

    def _load_cached_calendars(self) -> None:
        parsed: dict[str, IcsCalendar] = {}
        with self._lock:
            if self._store_locked:
                return
            feeds = list(self._feeds)
        for fc in feeds:
            path = self._cache_path(fc.id)
            if path is None or not path.is_file():
                continue
            try:
                raw_bytes = kept.read(path)
                text = raw_bytes.decode("utf-8", errors="replace")
            except kept.SealedFileError as exc:
                logger.warning("cached calendar %s is sealed and locked: %s", fc.id, exc)
                continue
            except OSError:
                continue
            cal = cal_ics.parse_ics(text, fallback_name=fc.name)
            if cal is not None:
                parsed[fc.id] = cal
        with self._lock:
            self._parsed = parsed
            self._cache_version += 1
            self._range_cache_key = None

    def _has_stale_enabled_feeds(self) -> bool:
        now_s = int(time.time())
        with self._lock:
            return any(
                fc.enabled and (fc.last_sync <= 0 or (now_s - fc.last_sync) >= REFRESH_INTERVAL_S)
                for fc in self._feeds
            )

    def _arm_timer(self) -> None:
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        if self._stopped:
            return
        with self._lock:
            has_enabled = (not self._store_locked) and any(fc.enabled for fc in self._feeds)
        if not has_enabled:
            return
        self._timer_id = GLib.timeout_add_seconds(REFRESH_INTERVAL_S, self._on_periodic_refresh)

    def _on_periodic_refresh(self) -> bool:
        self._timer_id = None
        if self._stopped:
            return False
        self.refresh_all(force=False)
        self._arm_timer()
        return False

    def _emit_updated(self) -> None:
        if self._stopped:
            return
        GLib.idle_add(lambda: ((self._on_updated() if not self._stopped else None), False)[1])

    # --- Public properties & CRUD ---

    @property
    def is_locked(self) -> bool:
        with self._lock:
            return self._store_locked

    @property
    def timezone_name(self) -> str:
        with self._lock:
            return self._timezone

    def set_timezone(self, tz_name: str) -> tuple[bool, str]:
        cleaned = tz_name.strip()
        if not cal_ics.is_valid_tz_name(cleaned):
            return (False, f"Unknown timezone: {cleaned}")
        with self._lock:
            if self._store_locked:
                return (False, "Calendars are locked — unlock your keyring and press Refresh")
            self._timezone = cleaned
            self._cache_version += 1
            self._range_cache_key = None
        self._save_store()
        self._on_updated()
        return (True, "")

    @property
    def is_refreshing(self) -> bool:
        with self._refresh_lock:
            return self._refreshing

    def list_feeds(self) -> list[FeedConfig]:
        with self._lock:
            return [FeedConfig(**fc.to_dict()) for fc in self._feeds]

    def add_feed(
        self,
        raw_url: str,
        name: str = "",
        color: Optional[str] = None,
    ) -> tuple[Optional[FeedConfig], Optional[str]]:
        norm_url, err = normalize_feed_source(raw_url)
        if err is not None or norm_url is None:
            return (None, err or "Invalid feed URL")
        with self._lock:
            if self._store_locked:
                return (None, "Calendars are locked — unlock your keyring and press Refresh")
            if len(self._feeds) >= MAX_FEEDS:
                return (None, f"Limit of {MAX_FEEDS} feeds reached")
            if any(fc.url == norm_url for fc in self._feeds):
                return (None, "That calendar is already added")
            chosen_col = (
                color
                if (color and color in FEED_PALETTE)
                else FEED_PALETTE[len(self._feeds) % len(FEED_PALETTE)]
            )
            default_name = name.strip() or redact_url(norm_url)
            feed = FeedConfig(
                id=uuid.uuid4().hex[:12],
                name=default_name,
                url=norm_url,
                color=chosen_col,
                enabled=True,
            )
            self._feeds.append(feed)
            self._cache_version += 1
            self._range_cache_key = None
        self._save_store()
        self._arm_timer()
        self.refresh_feed(feed.id)
        return (feed, None)

    def remove_feed(self, feed_id: str) -> None:
        with self._lock:
            if self._store_locked:
                return
            before = len(self._feeds)
            self._feeds = [fc for fc in self._feeds if fc.id != feed_id]
            self._parsed.pop(feed_id, None)
            self._cache_version += 1
            self._range_cache_key = None
            changed = len(self._feeds) != before
        if changed:
            cache_file = self._cache_path(feed_id)
            if cache_file is not None:
                try:
                    cache_file.unlink(missing_ok=True)
                except OSError:
                    pass
            self._save_store()
            self._arm_timer()
            self._on_updated()

    def set_feed_enabled(self, feed_id: str, enabled: bool) -> None:
        changed = False
        with self._lock:
            if self._store_locked:
                return
            for fc in self._feeds:
                if fc.id == feed_id and fc.enabled != enabled:
                    fc.enabled = enabled
                    self._cache_version += 1
                    self._range_cache_key = None
                    changed = True
                    break
        if changed:
            self._save_store()
            self._arm_timer()
            self._on_updated()
            if enabled:
                self.refresh_feed(feed_id)

    def cycle_feed_color(self, feed_id: str) -> None:
        changed = False
        with self._lock:
            if self._store_locked:
                return
            for fc in self._feeds:
                if fc.id == feed_id:
                    try:
                        idx = FEED_PALETTE.index(fc.color)
                    except ValueError:
                        idx = -1
                    fc.color = FEED_PALETTE[(idx + 1) % len(FEED_PALETTE)]
                    self._cache_version += 1
                    self._range_cache_key = None
                    changed = True
                    break
        if changed:
            self._save_store()
            self._on_updated()

    # --- Syncing & querying ---

    def refresh_feed(self, feed_id: str) -> None:
        with self._lock:
            if self._store_locked:
                return
            target = next(
                (FeedConfig(**fc.to_dict()) for fc in self._feeds if fc.id == feed_id),
                None,
            )
        if target is None or self._stopped:
            return
        threading.Thread(
            target=self._sync_batch,
            args=([target],),
            name="pillqube-cal-sync",
            daemon=True,
        ).start()

    def refresh_all(self, *, force: bool = True) -> None:
        if self._stopped:
            return
        with self._lock:
            locked = self._store_locked
        if locked:
            if not force:
                return
            with self._refresh_lock:
                if self._refreshing:
                    return
                self._refreshing = True
            threading.Thread(
                target=self._unlock_and_sync,
                args=(force,),
                name="pillqube-cal-unlock",
                daemon=True,
            ).start()
            return

        now_s = int(time.time())
        with self._lock:
            targets = [
                FeedConfig(**fc.to_dict())
                for fc in self._feeds
                if fc.enabled
                and (force or fc.last_sync <= 0 or (now_s - fc.last_sync) >= REFRESH_INTERVAL_S)
            ]
        if not targets:
            return
        with self._refresh_lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(
            target=self._sync_batch,
            args=(targets,),
            name="pillqube-cal-sync-all",
            daemon=True,
        ).start()

    def _unlock_and_sync(self, force: bool) -> None:
        try:
            if not self._try_unlock_store():
                return
            now_s = int(time.time())
            with self._lock:
                targets = [
                    FeedConfig(**fc.to_dict())
                    for fc in self._feeds
                    if fc.enabled
                    and (force or fc.last_sync <= 0 or (now_s - fc.last_sync) >= REFRESH_INTERVAL_S)
                ]
            if targets:
                self._sync_batch(targets, manage_flag=False)
        finally:
            with self._refresh_lock:
                self._refreshing = False
            self._emit_updated()

    def _sync_batch(self, targets: list[FeedConfig], *, manage_flag: bool = True) -> None:
        try:
            any_changed = False
            for snap in targets:
                if self._stopped:
                    return
                status, data, new_etag, new_lm, err = _fetch_feed_bytes(snap)
                now_s = int(time.time())

                if status == "ok" and data is not None:
                    text = data.decode("utf-8", errors="replace")
                    cal = cal_ics.parse_ics(text, fallback_name=snap.name)
                    if cal is None:
                        status = "error"
                        err = "Not a valid .ics calendar"
                    else:
                        cache_err = ""
                        cache_file = self._cache_path(snap.id)
                        if cache_file is not None:
                            use_seal = kept.has_sealer() or kept.is_sealed_file(cache_file)
                            try:
                                kept.write(cache_file, data, seal=use_seal)
                            except kept.SealedFileError:
                                cache_err = "Keyring locked — kept in memory only"
                                logger.warning("could not seal cached feed %s", snap.id)
                            except OSError:
                                logger.debug("could not cache feed %s", snap.id)
                        with self._lock:
                            self._parsed[snap.id] = cal
                            for fc in self._feeds:
                                if fc.id == snap.id:
                                    if cal.name and fc.name == redact_url(fc.url):
                                        fc.name = cal.name
                                    fc.etag = new_etag
                                    fc.last_modified = new_lm
                                    fc.last_sync = now_s
                                    fc.last_error = cache_err
                                    break
                            self._cache_version += 1
                            self._range_cache_key = None
                        any_changed = True

                if status == "not_modified":
                    with self._lock:
                        for fc in self._feeds:
                            if fc.id == snap.id:
                                fc.last_sync = now_s
                                fc.last_error = ""
                                break
                    any_changed = True
                elif status == "error":
                    logger.debug("feed sync failed for %s: %s", redact_url(snap.url), err)
                    with self._lock:
                        for fc in self._feeds:
                            if fc.id == snap.id:
                                fc.last_error = err
                                break
                    any_changed = True

            if any_changed:
                self._save_store()
        finally:
            if manage_flag:
                with self._refresh_lock:
                    self._refreshing = False
                self._emit_updated()

    def events_in_range(
        self,
        range_start: date,
        range_end: date,
    ) -> dict[date, list[CalendarEvent]]:
        with self._lock:
            cache_key = (range_start, range_end, self._cache_version, self._timezone)
            if cache_key == self._range_cache_key:
                return self._range_cache
            active_feeds = [
                (fc.id, fc.name, fc.rgba(), self._parsed.get(fc.id))
                for fc in self._feeds
                if fc.enabled and fc.id in self._parsed
            ]
            tz_name = self._timezone

        display_tz = cal_ics.resolve_display_tz(tz_name)
        combined: dict[date, list[CalendarEvent]] = {}
        for _fid, fname, colour, cal in active_feeds:
            if cal is None:
                continue
            named_cal = IcsCalendar(
                name=fname or cal.name,
                events=cal.events,
                custom_tzmap=cal.custom_tzmap,
            )
            expanded = cal_ics.expand_calendar(
                named_cal, range_start, range_end, colour, display_tz
            )
            for d_key, items in expanded.items():
                bucket = combined.setdefault(d_key, [])
                bucket.extend(items)

        for bucket in combined.values():
            bucket.sort(key=lambda ev: (not ev.all_day, ev.start, ev.title.lower()))

        with self._lock:
            if self._cache_version == cache_key[2] and self._timezone == cache_key[3]:
                self._range_cache_key = cache_key
                self._range_cache = combined
        return combined

    def shutdown(self) -> None:
        self._stopped = True
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
