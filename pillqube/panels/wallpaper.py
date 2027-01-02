"""Wallpapers panel: local and daily wallpaper picker for Linux desktops."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

import cairo

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.config import Backdrop, Rgba, Theme
from pillqube.core.constants import (
    APP_NAME,
    APP_VERSION,
    CONFIG_DIR,
    CONFIG_FILE,
    DATA_DIR,
    MAX_JSON_RESPONSE_BYTES,
    PanelId,
)
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Sizing & timing constants
CARD_W_PX = 112
CARD_H_PX = 63  # 16:9, fits two rows inside the 260 px default expanded island
CARD_GAP_PX = 8
CARD_RADIUS_PX = 12.0
RING_PX = 2.5
THUMB_DECODE_W = 288
THUMB_DECODE_H = 162
WHEEL_STEP_PX = 90.0
SCROLL_LOOKAHEAD_COLS = 4

FRESH_MS = 2 * 60 * 60_000  # 2 hours for remote listings
LOCAL_FRESH_MS = 60_000  # 1 minute for local folder scans
RETRY_MS = 20_000  # 20 seconds after a failure
DAILY_CHECK_SECONDS = 30 * 60

MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB download / local file cap
MAX_LOCAL_PICTURES = 120
MAX_SCAN_FILES = 2000
MAX_SCAN_DEPTH = 3
REQUEST_TIMEOUT_S = 10.0

BING_HOST = "www.bing.com"
BING_ARCHIVE_URL = (
    "https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=8&mkt=en-US"
)

_IMAGE_EXTS: frozenset[str] = frozenset((".jpg", ".jpeg", ".png", ".webp", ".bmp"))
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_WHITE = Rgba(0xFF, 0xFF, 0xFF, 0xFF)
_EMPTY_BG = Rgba(0x22, 0x22, 0x26, 0xFF)
_SHADE_BG = Rgba(0x00, 0x00, 0x00, 0x8C)
_TROUBLE_BG = Rgba(0x14, 0x14, 0x16, 0xEE)


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _today_num() -> int:
    return date.today().toordinal()


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _wall_dir() -> Path:
    folder = DATA_DIR / "wallpapers"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _thumbs_dir() -> Path:
    folder = _wall_dir() / "thumbs"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _yours_file() -> Path:
    return _wall_dir() / "yours.json"


# --- Domain types ---


class Section(str, Enum):
    DESKTOP = "desktop"
    FEATURED = "featured"
    PICTURES = "pictures"
    SAVED = "saved"


_SECTIONS: tuple[tuple[Section, str], ...] = (
    (Section.DESKTOP, "Desktop"),
    (Section.FEATURED, "Featured"),
    (Section.PICTURES, "Pictures"),
    (Section.SAVED, "Saved"),
)


def _parse_section(raw: Optional[str]) -> Optional[Section]:
    if not raw:
        return None
    cleaned = raw.strip().lower()
    for sec in Section:
        if sec.value == cleaned:
            return sec
    return None


@dataclass(frozen=True)
class Picture:
    id: str
    title: str = ""
    local_path: Optional[str] = None
    remote_url: Optional[str] = None


@dataclass(frozen=True)
class Pick:
    kind: str  # "yours" or "picture"
    picture_id: str = ""

    @classmethod
    def yours(cls) -> Pick:
        return cls(kind="yours", picture_id="")

    @classmethod
    def picture(cls, pic_id: str) -> Pick:
        return cls(kind="picture", picture_id=pic_id)

    def is_yours(self) -> bool:
        return self.kind == "yours"


@dataclass
class _Shelf:
    pictures: list[Picture] = field(default_factory=list)
    looking: bool = False
    looked: Optional[tuple[int, int, bool]] = None  # (now_ms, today_ord, ok)


@dataclass
class _CardRef:
    pick: Pick
    local_path: Optional[str]
    canvas: Gtk.DrawingArea
    chk_box: Gtk.Widget
    scrim: Gtk.Widget
    pixbuf: Optional[GdkPixbuf.Pixbuf] = None
    is_on: bool = False


@dataclass
class _Changes:
    """Coalesces rapid wallpaper clicks so only the latest queued pick applies next."""

    running: Optional[Pick] = None
    next_pick: Optional[Pick] = None

    def click(self, pick: Pick) -> Optional[Pick]:
        if self.running is None:
            self.running = pick
            return pick
        self.next_pick = pick if self.running != pick else None
        return None

    def done(self) -> Optional[Pick]:
        self.running = self.next_pick
        self.next_pick = None
        return self.running

    def marked(self) -> Optional[Pick]:
        return self.next_pick if self.next_pick is not None else self.running


# --- Pure helpers ---


def _is_stale(
    last: Optional[tuple[int, int, bool]],
    now_ms: int,
    today_num: int,
    fresh_ms: int,
) -> bool:
    if last is None:
        return True
    at_ms, day_num, ok = last
    if day_num != today_num:
        return True
    limit = fresh_ms if ok else RETRY_MS
    return (now_ms - at_ms) >= limit


def _daily_due(
    last: Optional[tuple[int, int, Section]],
    now_ms: int,
    today_num: int,
    section: Section,
) -> bool:
    if last is None:
        return True
    at_ms, day_num, sec = last
    if day_num != today_num or sec is not section:
        return True
    return (now_ms - at_ms) >= FRESH_MS


def _build_cards(pictures: list[Picture]) -> list[Pick]:
    out = [Pick.picture(p.id) for p in pictures]
    out.insert(min(len(out), 1), Pick.yours())
    return out


def _safe_cache_name(raw_id: str, suffix: str = ".jpg") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)[:48]
    if not cleaned:
        cleaned = hashlib.sha256(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:24]
    return f"{cleaned}{suffix}"


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return os.path.normpath(a) == os.path.normpath(b)


def _validate_bing_url(url: str) -> Optional[str]:
    if not url or any(ch.isspace() for ch in url) or "\x00" in url:
        return None
    full = urllib.parse.urljoin(f"https://{BING_HOST}/", url.strip())
    parsed = urllib.parse.urlparse(full)
    if (
        parsed.scheme != "https"
        or parsed.hostname != BING_HOST
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return full


class _BingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        safe = _validate_bing_url(newurl)
        if safe is None:
            raise urllib.error.URLError("Rejected unsafe redirect")
        return super().redirect_request(req, fp, code, msg, headers, safe)


_HTTP_OPENER = urllib.request.build_opener(_BingRedirectHandler())


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 12:
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        or data.startswith(b"BM")
    )


def _read_regular_image_bytes(path: str | Path) -> Optional[bytes]:
    p = Path(path)
    try:
        st = p.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_IMAGE_BYTES:
            return None
        with p.open("rb") as handle:
            raw = handle.read(MAX_IMAGE_BYTES + 1)
        if not raw or len(raw) > MAX_IMAGE_BYTES or not _looks_like_image(raw):
            return None
        return raw
    except OSError:
        return None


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


# --- Quote-aware comment-preserving TOML writer for [wallpapers] ---


def _scan_multiline_state(line: str, current: Optional[str]) -> Optional[str]:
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


def _split_comment(text: str) -> tuple[str, str]:
    quote: Optional[str] = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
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
        elif ch == "#":
            return (text[:i], text[i:])
        i += 1
    return (text, "")


def _format_toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def _format_toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cannot serialize non-finite float: {value!r}")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_scalar(x) for x in value) + "]"
    raise ValueError(f"unsupported TOML type: {type(value).__name__}")


def _dump_toml(table: dict[str, Any]) -> str:
    lines: list[str] = []

    def _emit(prefix: list[str], mapping: dict[str, Any], header: bool) -> None:
        scalars = []
        subs = []
        arrs = []
        for k, v in mapping.items():
            if isinstance(v, dict):
                subs.append((k, v))
            elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                arrs.append((k, v))
            else:
                scalars.append((k, v))
        if header and (scalars or not (subs or arrs)):
            if lines:
                lines.append("")
            lines.append("[" + ".".join(_format_toml_key(p) for p in prefix) + "]")
        for k, v in scalars:
            lines.append(f"{_format_toml_key(k)} = {_format_toml_scalar(v)}")
        for k, v in subs:
            _emit([*prefix, k], v, True)
        for k, items in arrs:
            hdr = ".".join(_format_toml_key(p) for p in (*prefix, k))
            for entry in items:
                if lines:
                    lines.append("")
                lines.append(f"[[{hdr}]]")
                _emit([*prefix, k], entry, False)

    _emit([], table, False)
    return "\n".join(lines) + ("\n" if lines else "")


def _save_wallpapers_cfg(section_val: str, daily_on: bool) -> bool:
    """Persist ``[wallpapers] from = ...`` and ``daily = ...`` atomically."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        logger.debug("could not read config.toml for wallpapers: %s", exc)
        return False

    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    updates: dict[str, str] = {
        "from": json.dumps(section_val, ensure_ascii=False),
        "daily": "true" if daily_on else "false",
    }

    lines = body.splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
    array_header_re = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")

    out: list[str] = []
    in_multiline: Optional[str] = None
    current_section = ""
    found_section = False
    written: set[str] = set()

    for raw_line in lines:
        ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else "")
        )
        line = raw_line[: len(raw_line) - len(ending)]

        if in_multiline is not None:
            in_multiline = _scan_multiline_state(line, in_multiline)
            out.append(raw_line)
            continue

        hdr = header_re.match(line)
        arr_hdr = array_header_re.match(line)
        if hdr or arr_hdr:
            if current_section == "wallpapers":
                for k, v_toml in updates.items():
                    if k not in written:
                        out.append(f"{k} = {v_toml}{ending or newline}")
                        written.add(k)
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == "wallpapers":
                found_section = True
            out.append(raw_line)
            continue

        if current_section == "wallpapers":
            matched_key: Optional[str] = None
            for k in updates:
                if k in written:
                    continue
                km = re.match(rf"^(\s*{re.escape(k)}\s*=\s*)(.+)$", line)
                if km:
                    _val, comment = _split_comment(km.group(2))
                    suffix = f" {comment}" if comment else ""
                    out.append(f"{km.group(1)}{updates[k]}{suffix}{ending}")
                    written.add(k)
                    matched_key = k
                    break
            if matched_key is not None:
                continue

        in_multiline = _scan_multiline_state(line, in_multiline)
        out.append(raw_line)

    if current_section == "wallpapers":
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        for k, v_toml in updates.items():
            if k not in written:
                out.append(f"{k} = {v_toml}{newline}")
                written.add(k)
    elif not found_section:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[wallpapers]{newline}")
        for k, v_toml in updates.items():
            out.append(f"{k} = {v_toml}{newline}")

    candidate = ("\ufeff" if has_bom else "") + "".join(out)
    try:
        parsed = config_mod.parse(candidate)
        if parsed.wallpapers.section != section_val or parsed.wallpapers.daily != daily_on:
            raise config_mod.ConfigError("wallpaper config mismatch")
        final_text = candidate
    except config_mod.ConfigError:
        if config_mod.tomllib is None:
            return False
        try:
            raw_tbl = config_mod.tomllib.loads(body)
        except Exception:  # noqa: BLE001
            return False
        sec_tbl = raw_tbl.setdefault("wallpapers", {})
        if not isinstance(sec_tbl, dict):
            raw_tbl["wallpapers"] = {}
            sec_tbl = raw_tbl["wallpapers"]
        sec_tbl["from"] = section_val
        sec_tbl["daily"] = bool(daily_on)
        try:
            final_text = _dump_toml(raw_tbl)
            config_mod.parse(final_text)
        except (ValueError, config_mod.ConfigError):
            return False

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, final_text.encode("utf-8"))
        return True
    except OSError as exc:
        logger.debug("could not save wallpapers config: %s", exc)
        return False


# --- Linux desktop wallpaper reading & applying ---


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = 4.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_cmd_env(),
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return (False, "")
    return (proc.returncode == 0, proc.stdout)


def _strip_gsettings_val(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        quote = val[0]
        return val[1:-1].replace(f"\\{quote}", quote).replace("\\\\", "\\")
    return val


def _uri_or_path_to_local(raw: str) -> Optional[str]:
    val = raw.strip()
    if not val or "\x00" in val:
        return None
    if val.startswith("file://"):
        parsed = urllib.parse.urlparse(val)
        if parsed.netloc not in ("", "localhost"):
            return None
        path_str = urllib.request.url2pathname(parsed.path)
        return path_str if path_str and os.path.isfile(path_str) else None
    return val if os.path.isabs(val) and os.path.isfile(val) else None


def _desktop_name() -> str:
    return (
        os.environ.get("XDG_CURRENT_DESKTOP", "")
        + ":"
        + os.environ.get("DESKTOP_SESSION", "")
    ).lower()


def _read_current_desktop_wallpaper() -> Optional[str]:
    """Return the active desktop wallpaper file path, if readable."""
    desk = _desktop_name()
    candidates: list[tuple[str, str]] = []
    if "cinnamon" in desk:
        candidates.append(("org.cinnamon.desktop.background", "picture-uri"))
    if "gnome" in desk or "ubuntu" in desk or "budgie" in desk:
        candidates.append(("org.gnome.desktop.background", "picture-uri"))
    if "mate" in desk:
        candidates.append(("org.mate.background", "picture-filename"))
    candidates.extend(
        (
            ("org.cinnamon.desktop.background", "picture-uri"),
            ("org.gnome.desktop.background", "picture-uri"),
            ("org.mate.background", "picture-filename"),
        )
    )

    if shutil.which("gsettings"):
        seen: set[tuple[str, str]] = set()
        for schema, key in candidates:
            if (schema, key) in seen:
                continue
            seen.add((schema, key))
            ok, out = _run_cmd(["gsettings", "get", schema, key])
            if ok:
                path = _uri_or_path_to_local(_strip_gsettings_val(out))
                if path:
                    return path

    if shutil.which("xfconf-query"):
        ok, out = _run_cmd(["xfconf-query", "-c", "xfce4-desktop", "-l"])
        if ok:
            for prop in out.splitlines():
                prop = prop.strip()
                if prop.startswith("/backdrop/") and prop.endswith("/last-image"):
                    ok_p, val = _run_cmd(["xfconf-query", "-c", "xfce4-desktop", "-p", prop])
                    if ok_p:
                        path = _uri_or_path_to_local(val)
                        if path:
                            return path
    return None


def _apply_desktop_wallpaper(path: str) -> Optional[str]:
    """Set ``path`` as the desktop wallpaper; return error text or ``None``."""
    if not path or "\x00" in path or not os.path.isfile(path):
        return "Picture file not found."
    abs_path = os.path.abspath(path)
    try:
        uri = Path(abs_path).as_uri()
    except ValueError:
        return "Invalid picture path."

    desk = _desktop_name()
    applied = False

    if shutil.which("gsettings"):
        if "cinnamon" in desk:
            ok, _ = _run_cmd(
                ["gsettings", "set", "org.cinnamon.desktop.background", "picture-uri", uri]
            )
            if ok:
                _run_cmd(
                    ["gsettings", "set", "org.cinnamon.desktop.background", "picture-options", "zoom"]
                )
                applied = True
        if not applied and ("gnome" in desk or "ubuntu" in desk or "budgie" in desk):
            ok, _ = _run_cmd(
                ["gsettings", "set", "org.gnome.desktop.background", "picture-uri", uri]
            )
            if ok:
                _run_cmd(
                    ["gsettings", "set", "org.gnome.desktop.background", "picture-uri-dark", uri]
                )
                applied = True
        if not applied and "mate" in desk:
            ok, _ = _run_cmd(
                ["gsettings", "set", "org.mate.background", "picture-filename", abs_path]
            )
            if ok:
                applied = True
        if not applied:
            for schema, key, value in (
                ("org.cinnamon.desktop.background", "picture-uri", uri),
                ("org.gnome.desktop.background", "picture-uri", uri),
                ("org.mate.background", "picture-filename", abs_path),
            ):
                ok_keys, keys_out = _run_cmd(["gsettings", "list-keys", schema])
                if ok_keys and key in keys_out.splitlines():
                    ok, _ = _run_cmd(["gsettings", "set", schema, key, value])
                    if ok:
                        applied = True
                        break

    if not applied and shutil.which("xfconf-query"):
        ok, out = _run_cmd(["xfconf-query", "-c", "xfce4-desktop", "-l"])
        if ok:
            for prop in out.splitlines():
                prop = prop.strip()
                if prop.startswith("/backdrop/") and prop.endswith("/last-image"):
                    ok_set, _ = _run_cmd(
                        ["xfconf-query", "-c", "xfce4-desktop", "-p", prop, "-s", abs_path]
                    )
                    if ok_set:
                        applied = True

    if not applied and shutil.which("feh"):
        ok, _ = _run_cmd(["feh", "--bg-fill", abs_path])
        if ok:
            applied = True

    return None if applied else "Couldn't change desktop wallpaper."


def _load_saved_yours() -> Optional[str]:
    try:
        data = kept.try_load(_yours_file(), dict, expected_type=dict)
    except (kept.SealedFileError, OSError, ValueError):
        return None
    raw = data.get("path")
    if isinstance(raw, str) and os.path.isfile(raw):
        return raw
    return None


def _ensure_yours_saved() -> Optional[str]:
    existing = _load_saved_yours()
    if existing:
        return existing
    current = _read_current_desktop_wallpaper()
    if current:
        try:
            kept.save(_yours_file(), {"path": current}, seal=False)
        except Exception:  # noqa: BLE001
            pass
        return current
    return None


# --- Local & Featured source loaders ---


def _scan_image_dirs(
    roots: list[Path],
    *,
    exclude_dirs: frozenset[str] = frozenset(),
) -> list[Picture]:
    found: list[tuple[float, Path]] = []
    seen_real: set[str] = set()
    scanned = 0

    for root in roots:
        if not root.is_dir() or scanned >= MAX_SCAN_FILES:
            continue
        root_depth = len(root.parts)
        for cur_dir, subdirs, files in os.walk(root, followlinks=False):
            if scanned >= MAX_SCAN_FILES:
                break
            cur_path = Path(cur_dir)
            if len(cur_path.parts) - root_depth >= MAX_SCAN_DEPTH:
                subdirs[:] = []
            else:
                subdirs[:] = sorted(
                    d for d in subdirs if not d.startswith(".") and d not in exclude_dirs
                )
            for fname in sorted(files):
                if scanned >= MAX_SCAN_FILES:
                    break
                if fname.startswith("."):
                    continue
                fpath = cur_path / fname
                if fpath.suffix.lower() not in _IMAGE_EXTS:
                    continue
                scanned += 1
                try:
                    st = fpath.stat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_IMAGE_BYTES:
                        continue
                    real = os.path.realpath(fpath)
                    if real in seen_real:
                        continue
                    seen_real.add(real)
                    found.append((st.st_mtime, fpath))
                except OSError:
                    continue

    found.sort(key=lambda pair: pair[0], reverse=True)
    pictures: list[Picture] = []
    for _mtime, path in found[:MAX_LOCAL_PICTURES]:
        pic_id = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        pictures.append(
            Picture(
                id=pic_id,
                title=path.stem.replace("_", " ").replace("-", " "),
                local_path=str(path),
            )
        )
    return pictures


def _fetch_bing_list() -> tuple[list[Picture], Optional[str]]:
    req = urllib.request.Request(
        BING_ARCHIVE_URL,
        headers={
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with _HTTP_OPENER.open(req, timeout=REQUEST_TIMEOUT_S) as resp:
            raw = resp.read(MAX_JSON_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        return ([], "Couldn't reach the wallpaper feed.")

    if len(raw) > MAX_JSON_RESPONSE_BYTES:
        return ([], "Wallpaper feed response was too large.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ([], "Couldn't read the wallpaper feed.")

    images = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(images, list):
        return ([], "No pictures returned.")

    pictures: list[Picture] = []
    for entry in images:
        if not isinstance(entry, dict):
            continue
        raw_url = entry.get("url")
        if not isinstance(raw_url, str):
            continue
        safe_url = _validate_bing_url(raw_url)
        if safe_url is None:
            continue
        raw_id = entry.get("startdate") or entry.get("hsh") or raw_url
        pic_id = _safe_cache_name(str(raw_id), suffix="")
        title = entry.get("title") if isinstance(entry.get("title"), str) else ""
        cached_file = _wall_dir() / _safe_cache_name(pic_id, ".jpg")
        pictures.append(
            Picture(
                id=pic_id,
                title=title,
                local_path=str(cached_file) if cached_file.is_file() else None,
                remote_url=safe_url,
            )
        )
    return (pictures, None if pictures else "No pictures returned.")


def _list_section_pictures(section: Section) -> tuple[list[Picture], Optional[str]]:
    if section is Section.DESKTOP:
        pics = _scan_image_dirs([Path("/usr/share/backgrounds")])
        return (pics, None if pics else "No desktop backgrounds found.")
    if section is Section.PICTURES:
        home = Path.home()
        pics = _scan_image_dirs(
            [
                home / "Pictures" / "Wallpapers",
                home / "Pictures",
                home / ".local" / "share" / "backgrounds",
            ]
        )
        return (pics, None if pics else "No pictures in ~/Pictures yet.")
    if section is Section.SAVED:
        pics = _scan_image_dirs([_wall_dir()], exclude_dirs=frozenset(("thumbs",)))
        return (pics, None if pics else "No saved wallpapers yet.")
    return _fetch_bing_list()


def _download_bing_image(pic: Picture) -> tuple[Optional[Path], Optional[str], bool]:
    """Return ``(local_path, error_msg, freshly_downloaded)``."""
    if pic.local_path and os.path.isfile(pic.local_path):
        return (Path(pic.local_path), None, False)
    if not pic.remote_url:
        return (None, "Picture source unavailable.", False)
    safe_url = _validate_bing_url(pic.remote_url)
    if safe_url is None:
        return (None, "Picture source was rejected.", False)

    dest = _wall_dir() / _safe_cache_name(pic.id, ".jpg")
    if dest.is_file():
        return (dest, None, False)

    req = urllib.request.Request(
        safe_url,
        headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
        method="GET",
    )
    try:
        with _HTTP_OPENER.open(req, timeout=REQUEST_TIMEOUT_S * 2) as resp:
            raw = resp.read(MAX_IMAGE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        return (None, "Couldn't download that picture.", False)

    if not raw or len(raw) > MAX_IMAGE_BYTES or not _looks_like_image(raw):
        return (None, "Downloaded picture was invalid.", False)
    try:
        kept.write_plain(dest, raw)
    except OSError:
        return (None, "Couldn't save that picture.", False)
    return (dest, None, True)


def _decode_thumb_bytes(raw: bytes) -> Optional[GdkPixbuf.Pixbuf]:
    """Decode raw bytes to a compact EXIF-oriented Pixbuf (safe on worker threads)."""
    if not raw:
        return None
    loader = GdkPixbuf.PixbufLoader()
    closed = False

    def _on_size(ldr: GdkPixbuf.PixbufLoader, w: int, h: int) -> None:
        if w <= 0 or h <= 0:
            return
        scale = max(THUMB_DECODE_W / float(w), THUMB_DECODE_H / float(h))
        if scale < 1.0:
            ldr.set_size(max(1, int(round(w * scale))), max(1, int(round(h * scale))))

    loader.connect("size-prepared", _on_size)
    try:
        loader.write(raw)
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


def _save_thumb_cache(cache_path: Path, pb: GdkPixbuf.Pixbuf) -> None:
    try:
        ok, buf = pb.save_to_bufferv("jpeg", ["quality"], ["82"])
        if ok and buf:
            kept.write_plain(cache_path, bytes(buf))
    except (GLib.Error, TypeError, ValueError, OSError):
        pass


def _build_thumb_pixbuf(pic: Picture) -> tuple[Optional[GdkPixbuf.Pixbuf], bool]:
    """Load cached thumbnail or decode and cache one off the UI thread.

    Returns ``(pixbuf_or_none, freshly_downloaded_remote)``.
    """
    cache_path = _thumbs_dir() / _safe_cache_name(pic.id, ".jpg")
    src_path: Optional[Path] = (
        Path(pic.local_path) if (pic.local_path and os.path.isfile(pic.local_path)) else None
    )

    if cache_path.is_file():
        use_cache = True
        if src_path is not None:
            try:
                use_cache = cache_path.stat().st_mtime >= src_path.stat().st_mtime
            except OSError:
                use_cache = False
        if use_cache:
            raw_cached = _read_regular_image_bytes(cache_path)
            if raw_cached is not None:
                pb = _decode_thumb_bytes(raw_cached)
                if pb is not None:
                    return (pb, False)

    freshly_downloaded = False
    src_bytes: Optional[bytes] = None
    if src_path is not None:
        src_bytes = _read_regular_image_bytes(src_path)
    elif pic.remote_url:
        downloaded, _err, freshly_downloaded = _download_bing_image(pic)
        if downloaded is not None:
            src_bytes = _read_regular_image_bytes(downloaded)

    if not src_bytes:
        return (None, freshly_downloaded)

    pb = _decode_thumb_bytes(src_bytes)
    if pb is not None:
        _save_thumb_cache(cache_path, pb)
    return (pb, freshly_downloaded)


def _extract_wallpaper_theme(pixbuf: GdkPixbuf.Pixbuf) -> Optional[Theme]:
    tiny = pixbuf.scale_simple(24, 24, GdkPixbuf.InterpType.BILINEAR)
    if tiny is None:
        return None
    pixels = tiny.get_pixels()
    stride = tiny.get_rowstride()
    n_ch = tiny.get_n_channels()
    w, h = tiny.get_width(), tiny.get_height()

    avg_r = avg_g = avg_b = count = 0.0
    acc_r = acc_g = acc_b = acc_w = 0.0
    for y in range(h):
        row = y * stride
        for x in range(w):
            i = row + x * n_ch
            if n_ch >= 4 and pixels[i + 3] < 128:
                continue
            r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
            avg_r += r
            avg_g += g
            avg_b += b
            count += 1.0
            hi = max(r, g, b)
            lo = min(r, g, b)
            if hi >= 50 and lo <= 220:
                sat = (hi - lo) / float(hi)
                if sat >= 0.22:
                    wt = sat * sat
                    acc_r += r * wt
                    acc_g += g * wt
                    acc_b += b * wt
                    acc_w += wt

    if count <= 0.0:
        return None
    br = round(avg_r / count * 0.45)
    bg = round(avg_g / count * 0.45)
    bb = round(avg_b / count * 0.45)
    accent = (
        Rgba(
            max(0, min(255, round(acc_r / acc_w))),
            max(0, min(255, round(acc_g / acc_w))),
            max(0, min(255, round(acc_b / acc_w))),
            255,
        )
        if acc_w > 0.0
        else Rgba(0x2B, 0xE4, 0xEA, 255)
    )
    return Theme(
        backdrop=Backdrop.GLASS,
        tint=Rgba(max(0, min(255, br)), max(0, min(255, bg)), max(0, min(255, bb)), 0xB8),
        text=Rgba(0xFF, 0xFF, 0xFF, 0xFF),
        subtext=Rgba(0xFF, 0xFF, 0xFF, 0x99),
        accent=accent,
    )


# --- Wallpapers Panel ---


class WallPanel(BasePanel):
    """GTK 3 Wallpapers tab with two-row horizontal strip, section chips, and daily toggle."""

    panel_id = PanelId.WALLPAPER

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._shelves: dict[Section, _Shelf] = {}
        self._section: Section = Section.DESKTOP
        self._section_picked: bool = False
        self._daily: Optional[Section] = None
        self._daily_at: Optional[tuple[int, int, Section]] = None
        self._daily_running: bool = False
        self._daily_timer: Optional[int] = None

        self._thumbs: dict[str, GdkPixbuf.Pixbuf] = {}  # keyed by "yours" or pic_id
        self._card_refs: list[_CardRef] = []
        self._grid_sig: Optional[tuple[Any, ...]] = None
        self._current: Optional[Pick] = None
        self._current_path: Optional[str] = None
        self._yours_path: Optional[str] = None
        self._changes = _Changes()
        self._trouble: Optional[str] = None
        self._open_gen: int = 0
        self._stopped: bool = False
        self._updating_ui: bool = False

        # Single sequential background thumbnail loader queue
        self._thumb_lock = threading.Lock()
        self._thumb_queue: deque[tuple[int, Picture]] = deque()
        self._thumb_queued: set[tuple[int, str]] = set()
        self._thumb_worker_active: bool = False

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

        self._sync_daily_cfg()
        self._sync_daily_timer()

    def _theme(self) -> Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else Theme()

    def _shelf(self, section: Optional[Section] = None) -> _Shelf:
        sec = section if section is not None else self._section
        return self._shelves.setdefault(sec, _Shelf())

    def _sync_daily_cfg(self) -> None:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return
        active = _parse_section(cfg.wallpapers.active_section())
        self._daily = active
        if not self._section_picked:
            configured = _parse_section(cfg.wallpapers.section)
            if configured is not None:
                self._section = configured

    def _sync_daily_timer(self) -> None:
        if self._daily is not None and not self._stopped:
            if self._daily_timer is None:
                self._daily_timer = GLib.timeout_add_seconds(
                    DAILY_CHECK_SECONDS, self._on_daily_tick
                )
        elif self._daily_timer is not None:
            GLib.source_remove(self._daily_timer)
            self._daily_timer = None

    def _on_daily_tick(self) -> bool:
        if self._stopped or self._daily is None:
            self._daily_timer = None
            return False
        self._maybe_run_daily(self._daily)
        return True

    def _is_card_active(self, pick: Pick, local_path: Optional[str]) -> bool:
        if self._current_path:
            if pick.is_yours() and _same_path(self._current_path, self._yours_path):
                return True
            if not pick.is_yours() and _same_path(self._current_path, local_path):
                return True
        return self._current == pick

    def _clear_thumb_memory(self) -> None:
        with self._thumb_lock:
            self._thumb_queue.clear()
            self._thumb_queued.clear()
        self._thumbs.clear()
        for ref in self._card_refs:
            ref.pixbuf = None

    # --- CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        chip_on = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x28)
        chip_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x16)
        btn_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x24)
        btn_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x34)

        css = f"""
        .pq-wall-chip {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 11px;
            padding: 1px 9px;
            font-size: 11px;
            font-weight: 600;
            min-height: 22px;
        }}
        .pq-wall-chip:hover {{
            background-color: {chip_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-wall-chip-on {{
            background-color: {chip_on.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-wall-daily-dot {{
            background-color: {theme.accent.to_css()};
            border-radius: 2px;
            min-width: 4px;
            min-height: 4px;
        }}
        .pq-wall-daily-lbl {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
            font-weight: 600;
        }}
        .pq-wall-daily-lbl-on {{
            color: {theme.text.to_css()};
        }}
        .pq-wall-card-btn {{
            background-image: none;
            background-color: transparent;
            border: none;
            border-radius: 12px;
            padding: 0;
        }}
        .pq-wall-badge {{
            background-color: {_SHADE_BG.to_css()};
            color: {_WHITE.to_css()};
            font-size: 10px;
            font-weight: 600;
            border-radius: 8px;
            padding: 1px 6px;
        }}
        .pq-wall-check {{
            background-color: {_SHADE_BG.to_css()};
            color: {_WHITE.to_css()};
            border-radius: 9px;
            min-width: 18px;
            min-height: 18px;
        }}
        .pq-wall-changing {{
            background-color: {_SHADE_BG.to_css()};
            color: {_WHITE.to_css()};
            font-size: 11px;
            font-weight: 600;
            border-radius: 12px;
        }}
        .pq-wall-trouble {{
            background-color: {_TROUBLE_BG.to_css()};
            color: {_WHITE.to_css()};
            font-size: 11.5px;
            font-weight: 600;
            border-radius: 13px;
            padding: 4px 14px;
        }}
        .pq-wall-empty {{
            color: {theme.subtext.to_css()};
            font-size: 12px;
        }}
        .pq-wall-retry {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 15px;
            padding: 4px 16px;
            font-size: 12px;
            font-weight: 600;
            min-height: 28px;
        }}
        .pq-wall-retry:hover {{
            background-color: {btn_hover.to_css()};
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("wallpaper CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        # Header row: section chips on left, Daily label + switch on right
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._chip_buttons: dict[Section, Gtk.Button] = {}
        self._chip_dots: dict[Section, Gtk.Box] = {}
        for sec, label in _SECTIONS:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-wall-chip")
            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            inner.pack_start(Gtk.Label(label=label), False, False, 0)
            dot = Gtk.Box()
            dot.set_size_request(4, 4)
            dot.set_valign(Gtk.Align.CENTER)
            dot.get_style_context().add_class("pq-wall-daily-dot")
            dot.set_no_show_all(True)
            inner.pack_start(dot, False, False, 0)
            btn.add(inner)
            btn.connect("clicked", self._on_section_clicked, sec)
            head.pack_start(btn, False, False, 0)
            self._chip_buttons[sec] = btn
            self._chip_dots[sec] = dot

        self._daily_lbl = Gtk.Label(label="Daily")
        self._daily_lbl.get_style_context().add_class("pq-wall-daily-lbl")
        self._daily_sw = Gtk.Switch()
        self._daily_sw.set_valign(Gtk.Align.CENTER)
        self._daily_sw.set_can_focus(False)
        self._daily_sw.connect("state-set", self._on_daily_toggled)

        head.pack_end(self._daily_sw, False, False, 0)
        head.pack_end(self._daily_lbl, False, False, 4)

        # Body overlay: two-row horizontal scroll strip (or empty state) + trouble pill
        body_overlay = Gtk.Overlay()
        body_overlay.set_vexpand(True)

        self._body_stack = Gtk.Stack()
        self._body_stack.set_transition_type(Gtk.StackTransitionType.NONE)

        empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        empty_box.set_valign(Gtk.Align.CENTER)
        empty_box.set_halign(Gtk.Align.CENTER)
        self._empty_lbl = Gtk.Label()
        self._empty_lbl.get_style_context().add_class("pq-wall-empty")
        self._retry_btn = Gtk.Button(label="Try again")
        self._retry_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._retry_btn.set_focus_on_click(False)
        self._retry_btn.set_halign(Gtk.Align.CENTER)
        self._retry_btn.get_style_context().add_class("pq-wall-retry")
        self._retry_btn.set_no_show_all(True)
        self._retry_btn.connect("clicked", self._on_retry_clicked)
        empty_box.pack_start(self._empty_lbl, False, False, 0)
        empty_box.pack_start(self._retry_btn, False, False, 0)
        self._body_stack.add_named(empty_box, "empty")

        self._grid = Gtk.Grid()
        self._grid.set_row_spacing(CARD_GAP_PX)
        self._grid.set_column_spacing(CARD_GAP_PX)
        self._grid.set_row_homogeneous(True)
        self._grid.set_column_homogeneous(True)
        self._grid.set_valign(Gtk.Align.CENTER)

        self._strip_scroll = Gtk.ScrolledWindow()
        self._strip_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._strip_scroll.set_overlay_scrolling(True)
        self._strip_scroll.add(self._grid)
        self._strip_scroll.add_events(Gdk.EventMask.SCROLL_MASK)
        self._strip_scroll.connect("scroll-event", self._on_strip_scroll)
        hadj = self._strip_scroll.get_hadjustment()
        if hadj is not None:
            hadj.connect("value-changed", self._on_strip_scroll_changed)
        self._body_stack.add_named(self._strip_scroll, "strip")

        self._trouble_lbl = Gtk.Label()
        self._trouble_lbl.get_style_context().add_class("pq-wall-trouble")
        self._trouble_lbl.set_halign(Gtk.Align.CENTER)
        self._trouble_lbl.set_valign(Gtk.Align.END)
        self._trouble_lbl.set_margin_bottom(6)
        self._trouble_lbl.set_no_show_all(True)

        body_overlay.add(self._body_stack)
        body_overlay.add_overlay(self._trouble_lbl)
        body_overlay.set_overlay_pass_through(self._trouble_lbl, True)

        root.pack_start(head, False, False, 0)
        root.pack_start(body_overlay, True, True, 0)

        self._apply_css()
        root.show_all()
        self._sync_header()
        self._refresh_strip()
        return root

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._open_gen += 1
        self._sync_daily_cfg()
        self._trouble = None
        self._theme_sig = None
        self._apply_css()
        self._scroll_start()
        self._look_section(self._section)
        self._refresh_ui()

    def on_close(self) -> None:
        super().on_close()
        self._open_gen += 1
        self._clear_thumb_memory()

    def on_rest(self) -> None:
        if not self._is_open:
            self._clear_thumb_memory()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._sync_daily_cfg()
            self._sync_daily_timer()
            self._theme_sig = None
            self._apply_css()
            if self._is_open:
                self._sync_header()
        elif event_name == "daily_wallpaper":
            if self._daily is not None:
                self._maybe_run_daily(self._daily)

    def shutdown(self) -> None:
        self._stopped = True
        self._open_gen += 1
        if self._daily_timer is not None:
            GLib.source_remove(self._daily_timer)
            self._daily_timer = None
        self._clear_thumb_memory()
        self._card_refs.clear()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Section loading & sequential thumbnail queue ---

    def _look_section(self, section: Section) -> None:
        gen = self._open_gen
        shelf = self._shelf(section)
        fresh_ms = FRESH_MS if section is Section.FEATURED else LOCAL_FRESH_MS
        today_num = _today_num()
        need_refresh = not shelf.looking and _is_stale(
            shelf.looked, _now_ms(), today_num, fresh_ms
        )

        need_yours_thumb = "yours" not in self._thumbs
        run_background(
            lambda need=need_yours_thumb: self._probe_current_and_yours(need),
            lambda res, err, g=gen: self._on_current_probed(g, res, err),
        )

        if not need_refresh:
            self._queue_visible_thumbs()
            return

        shelf.looking = True

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped:
                return
            sh = self._shelf(section)
            sh.looking = False
            if err is not None or not isinstance(result, tuple):
                sh.looked = (_now_ms(), _today_num(), False)
                if section is self._section:
                    self._trouble = "Couldn't load wallpapers."
            else:
                pics, err_msg = result
                sh.pictures = list(pics)
                ok = err_msg is None or bool(pics)
                sh.looked = (_now_ms(), _today_num(), ok)
                if section is self._section:
                    self._trouble = err_msg if (err_msg and not pics) else None

            if self._is_open and section is self._section:
                self._refresh_ui()
                if gen == self._open_gen:
                    self._queue_visible_thumbs()

        run_background(lambda s=section: _list_section_pictures(s), _done)

    @staticmethod
    def _probe_current_and_yours(
        need_yours_thumb: bool,
    ) -> tuple[Optional[str], Optional[str], Optional[GdkPixbuf.Pixbuf]]:
        current = _read_current_desktop_wallpaper()
        yours = _load_saved_yours() or current
        yours_pb: Optional[GdkPixbuf.Pixbuf] = None
        if need_yours_thumb and yours and os.path.isfile(yours):
            yours_id = "yours-" + hashlib.sha256(yours.encode("utf-8")).hexdigest()[:12]
            yours_pb, _dl = _build_thumb_pixbuf(Picture(id=yours_id, local_path=yours))
        return (current, yours, yours_pb)

    def _on_current_probed(self, gen: int, result: Any, err: Optional[Exception]) -> None:
        if self._stopped or err is not None or not isinstance(result, tuple):
            return
        current, yours, yours_pb = result
        self._current_path = current
        self._yours_path = yours
        if yours_pb is not None and self._is_open and gen == self._open_gen:
            self._thumbs["yours"] = yours_pb
        if self._is_open and self._widget is not None:
            self._sync_card_states()

    def _queue_visible_thumbs(self) -> None:
        if self._stopped or not self._is_open or self._widget is None:
            return
        shelf = self._shelf(self._section)
        if not shelf.pictures:
            return

        gen = self._open_gen
        hadj = self._strip_scroll.get_hadjustment()
        col_stride = float(CARD_W_PX + CARD_GAP_PX)
        if hadj is not None and hadj.get_page_size() > 1.0:
            first_col = max(0, int(hadj.get_value() // col_stride) - 1)
            last_col = int((hadj.get_value() + hadj.get_page_size()) // col_stride) + SCROLL_LOOKAHEAD_COLS
        else:
            first_col = 0
            last_col = 8

        lo = max(0, first_col * 2 - 1)
        hi = min(len(shelf.pictures), (last_col + 1) * 2)
        added = False
        with self._thumb_lock:
            for pic in shelf.pictures[lo:hi]:
                if pic.id in self._thumbs:
                    continue
                key = (gen, pic.id)
                if key in self._thumb_queued:
                    continue
                self._thumb_queued.add(key)
                self._thumb_queue.append((gen, pic))
                added = True
            should_start = added and not self._thumb_worker_active
            if should_start:
                self._thumb_worker_active = True

        if should_start:
            run_background(self._run_thumb_worker)

    def _run_thumb_worker(self) -> None:
        while not self._stopped:
            with self._thumb_lock:
                if not self._thumb_queue:
                    self._thumb_worker_active = False
                    return
                gen, pic = self._thumb_queue.popleft()
                self._thumb_queued.discard((gen, pic.id))

            if gen != self._open_gen:
                continue

            pb, freshly_downloaded = _build_thumb_pixbuf(pic)
            if self._stopped or gen != self._open_gen:
                continue
            if pb is not None or freshly_downloaded:
                GLib.idle_add(self._on_thumb_ready, gen, pic.id, pb, freshly_downloaded)

    def _on_thumb_ready(
        self,
        gen: int,
        pic_id: str,
        pixbuf: Optional[GdkPixbuf.Pixbuf],
        freshly_downloaded: bool,
    ) -> bool:
        if freshly_downloaded:
            self._shelf(Section.SAVED).looked = None
        if self._stopped or not self._is_open or gen != self._open_gen:
            return False
        if pixbuf is not None:
            self._thumbs[pic_id] = pixbuf
            for ref in self._card_refs:
                if not ref.pick.is_yours() and ref.pick.picture_id == pic_id:
                    ref.pixbuf = pixbuf
                    ref.canvas.queue_draw()
        return False

    # --- Applying wallpapers & daily rotation ---

    def _start_apply(self, pick: Pick) -> None:
        def _work() -> tuple[Optional[str], Optional[str], Optional[Theme], bool]:
            _ensure_yours_saved()
            freshly_downloaded = False
            if pick.is_yours():
                path_str = _load_saved_yours()
                if not path_str:
                    return (None, "Original wallpaper isn't saved yet.", None, False)
                err = _apply_desktop_wallpaper(path_str)
                if err:
                    return (None, err, None, False)
                chosen_path = Path(path_str)
            else:
                target_pic: Optional[Picture] = None
                for shelf in self._shelves.values():
                    for item in shelf.pictures:
                        if item.id == pick.picture_id:
                            target_pic = item
                            break
                    if target_pic is not None:
                        break
                if target_pic is None:
                    return (None, "That picture is no longer listed.", None, False)

                if target_pic.local_path and os.path.isfile(target_pic.local_path):
                    chosen_path = Path(target_pic.local_path)
                else:
                    downloaded, dl_err, freshly_downloaded = _download_bing_image(target_pic)
                    if downloaded is None:
                        return (None, dl_err or "Couldn't download picture.", None, False)
                    chosen_path = downloaded

                err = _apply_desktop_wallpaper(str(chosen_path))
                if err:
                    return (None, err, None, freshly_downloaded)

            theme: Optional[Theme] = None
            raw = _read_regular_image_bytes(chosen_path)
            if raw is not None:
                pb = _decode_thumb_bytes(raw)
                if pb is not None:
                    theme = _extract_wallpaper_theme(pb)
            return (str(chosen_path), None, theme, freshly_downloaded)

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped:
                return
            if err is not None or not isinstance(result, tuple):
                self._trouble = "Couldn't change desktop wallpaper."
            else:
                applied_path, apply_err, theme, freshly_downloaded = result
                if freshly_downloaded:
                    self._shelf(Section.SAVED).looked = None
                self._trouble = apply_err
                if apply_err is None and applied_path:
                    self._current = pick
                    self._current_path = applied_path
                    if theme is not None and config_mod.set_wallpaper_theme(theme):
                        emit = getattr(self.app, "emit_event", None)
                        if callable(emit):
                            emit("wallpaper_colours", None)

            next_pick = self._changes.done()
            if next_pick is not None:
                self._start_apply(next_pick)
            if self._is_open and self._widget is not None:
                self._sync_card_states()
                self._refresh_trouble()

        run_background(_work, _done)

    def _maybe_run_daily(self, section: Section) -> None:
        today_num = _today_num()
        if (
            self._daily_running
            or self._changes.running is not None
            or not _daily_due(self._daily_at, _now_ms(), today_num, section)
        ):
            return
        self._daily_running = True
        self._daily_at = (_now_ms(), today_num, section)

        def _work() -> tuple[Optional[str], Optional[str], Optional[Pick], Optional[Theme], bool]:
            pics, err = _list_section_pictures(section)
            if not pics:
                return (None, err or "No daily picture available.", None, None, False)
            _ensure_yours_saved()
            chosen = pics[today_num % len(pics)] if section is not Section.FEATURED else pics[0]
            freshly_downloaded = False
            if chosen.local_path and os.path.isfile(chosen.local_path):
                path = Path(chosen.local_path)
            else:
                path_opt, dl_err, freshly_downloaded = _download_bing_image(chosen)
                if path_opt is None:
                    return (None, dl_err or "Couldn't download today's picture.", None, None, False)
                path = path_opt
            apply_err = _apply_desktop_wallpaper(str(path))
            if apply_err:
                return (None, apply_err, None, None, freshly_downloaded)
            theme: Optional[Theme] = None
            raw = _read_regular_image_bytes(path)
            if raw is not None:
                pb = _decode_thumb_bytes(raw)
                if pb is not None:
                    theme = _extract_wallpaper_theme(pb)
            return (str(path), None, Pick.picture(chosen.id), theme, freshly_downloaded)

        def _done(result: Any, exc: Optional[Exception]) -> None:
            self._daily_running = False
            if self._stopped:
                return
            if exc is not None or not isinstance(result, tuple):
                self._daily_at = None
                return
            applied_path, err_msg, pick, theme, freshly_downloaded = result
            if freshly_downloaded:
                self._shelf(Section.SAVED).looked = None
            if err_msg:
                self._daily_at = None
                if self._is_open:
                    self._trouble = err_msg
                    self._refresh_trouble()
                return
            self._current_path = applied_path
            if pick is not None:
                self._current = pick
            if theme is not None and config_mod.set_wallpaper_theme(theme):
                emit = getattr(self.app, "emit_event", None)
                if callable(emit):
                    emit("wallpaper_colours", None)
            if self._is_open and self._widget is not None:
                self._sync_card_states()

        run_background(_work, _done)

    # --- UI updates ---

    def _scroll_start(self) -> None:
        if self._widget is None:
            return
        adj = self._strip_scroll.get_hadjustment()
        if adj is not None:
            adj.set_value(0.0)

    def _sync_header(self) -> None:
        if self._widget is None:
            return
        for sec, btn in self._chip_buttons.items():
            ctx = btn.get_style_context()
            if sec is self._section:
                ctx.add_class("pq-wall-chip-on")
            else:
                ctx.remove_class("pq-wall-chip-on")
            self._chip_dots[sec].set_visible(self._daily is sec)

        is_daily = self._daily is self._section
        self._updating_ui = True
        try:
            self._daily_sw.set_active(is_daily)
            self._daily_sw.set_state(is_daily)
        finally:
            self._updating_ui = False

        lbl_ctx = self._daily_lbl.get_style_context()
        if is_daily:
            lbl_ctx.add_class("pq-wall-daily-lbl-on")
        else:
            lbl_ctx.remove_class("pq-wall-daily-lbl-on")

    def _refresh_trouble(self) -> None:
        if self._widget is None:
            return
        if self._trouble:
            self._trouble_lbl.set_text(self._trouble)
            self._trouble_lbl.show()
        else:
            self._trouble_lbl.hide()

    def _refresh_ui(self) -> None:
        self._sync_header()
        self._refresh_strip()
        self._refresh_trouble()

    def _sync_card_states(self) -> None:
        marked = self._changes.marked()
        for ref in self._card_refs:
            thumb_key = "yours" if ref.pick.is_yours() else ref.pick.picture_id
            pb = self._thumbs.get(thumb_key)
            if pb is not ref.pixbuf:
                ref.pixbuf = pb
                ref.canvas.queue_draw()

            is_on = self._is_card_active(ref.pick, ref.local_path)
            if is_on != ref.is_on:
                ref.is_on = is_on
                ref.chk_box.set_visible(is_on)
                ref.canvas.queue_draw()

            ref.scrim.set_visible(marked == ref.pick)

    def _refresh_strip(self) -> None:
        if self._widget is None:
            return
        shelf = self._shelf(self._section)
        if not shelf.pictures:
            self._grid_sig = ()
            self._card_refs.clear()
            _clear_children(self._grid)
            if shelf.looking:
                self._empty_lbl.set_text("Getting today's pictures…")
                self._retry_btn.hide()
            else:
                self._empty_lbl.set_text(
                    self._trouble or "No pictures found in this section."
                )
                self._retry_btn.set_visible(self._section is Section.FEATURED)
            self._body_stack.set_visible_child_name("empty")
            return

        pic_by_id = {p.id: p for p in shelf.pictures}
        cards = _build_cards(shelf.pictures)
        sig = (
            self._section,
            tuple((p.kind, p.picture_id) for p in cards),
        )
        if sig == self._grid_sig:
            self._sync_card_states()
            self._body_stack.set_visible_child_name("strip")
            return

        self._grid_sig = sig
        self._card_refs.clear()
        _clear_children(self._grid)

        for idx, pick in enumerate(cards):
            pic_meta = None if pick.is_yours() else pic_by_id.get(pick.picture_id)
            btn, ref = self._build_card_widget(
                pick,
                pic_meta,
                is_todays=(idx == 0 and self._section is Section.FEATURED),
            )
            self._card_refs.append(ref)
            self._grid.attach(btn, idx // 2, idx % 2, 1, 1)

        self._grid.show_all()
        self._sync_card_states()
        self._body_stack.set_visible_child_name("strip")

    def _build_card_widget(
        self,
        pick: Pick,
        pic_meta: Optional[Picture],
        *,
        is_todays: bool,
    ) -> tuple[Gtk.Widget, _CardRef]:
        local_path = pic_meta.local_path if pic_meta is not None else None
        is_on = self._is_card_active(pick, local_path)
        is_changing = self._changes.marked() == pick
        thumb_key = "yours" if pick.is_yours() else pick.picture_id
        pixbuf = self._thumbs.get(thumb_key)

        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_focus_on_click(False)
        btn.set_size_request(CARD_W_PX, CARD_H_PX)
        btn.get_style_context().add_class("pq-wall-card-btn")
        if pick.is_yours():
            btn.set_tooltip_text("Restore your original wallpaper")
        elif pic_meta is not None and pic_meta.title:
            btn.set_tooltip_text(pic_meta.title)

        overlay = Gtk.Overlay()
        overlay.set_size_request(CARD_W_PX, CARD_H_PX)

        canvas = Gtk.DrawingArea()
        canvas.set_size_request(CARD_W_PX, CARD_H_PX)
        overlay.add(canvas)

        tag_text: Optional[str] = (
            "Yours" if pick.is_yours() else ("Today's" if is_todays else None)
        )
        if tag_text:
            tag = Gtk.Label(label=tag_text)
            tag.get_style_context().add_class("pq-wall-badge")
            tag.set_halign(Gtk.Align.START)
            tag.set_valign(Gtk.Align.END)
            tag.set_margin_start(6)
            tag.set_margin_bottom(5)
            overlay.add_overlay(tag)
            overlay.set_overlay_pass_through(tag, True)

        chk_box = Gtk.Box()
        chk_box.get_style_context().add_class("pq-wall-check")
        chk_box.set_halign(Gtk.Align.END)
        chk_box.set_valign(Gtk.Align.START)
        chk_box.set_margin_end(6)
        chk_box.set_margin_top(5)
        chk_box.set_no_show_all(True)
        chk_icon = Gtk.Image.new_from_icon_name("object-select-symbolic", Gtk.IconSize.MENU)
        chk_icon.set_pixel_size(11)
        chk_icon.show()
        chk_box.pack_start(chk_icon, True, True, 0)
        chk_box.set_visible(is_on)
        overlay.add_overlay(chk_box)
        overlay.set_overlay_pass_through(chk_box, True)

        scrim = Gtk.Label(label="Changing…")
        scrim.get_style_context().add_class("pq-wall-changing")
        scrim.set_halign(Gtk.Align.FILL)
        scrim.set_valign(Gtk.Align.FILL)
        scrim.set_no_show_all(True)
        scrim.set_visible(is_changing)
        overlay.add_overlay(scrim)
        overlay.set_overlay_pass_through(scrim, True)

        ref = _CardRef(
            pick=pick,
            local_path=local_path,
            canvas=canvas,
            chk_box=chk_box,
            scrim=scrim,
            pixbuf=pixbuf,
            is_on=is_on,
        )
        canvas.connect("draw", self._draw_card_canvas, ref)

        btn.add(overlay)
        btn.connect("clicked", self._on_card_clicked, pick)
        return (btn, ref)

    def _draw_card_canvas(
        self,
        widget: Gtk.DrawingArea,
        cr: cairo.Context,
        ref: _CardRef,
    ) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        if aw <= 2.0 or ah <= 2.0:
            return False

        theme = self._theme()
        pixbuf = ref.pixbuf
        if ref.is_on:
            _rounded_rect(cr, 0.0, 0.0, aw, ah, CARD_RADIUS_PX)
            cr.set_source_rgba(
                theme.accent.r / 255.0,
                theme.accent.g / 255.0,
                theme.accent.b / 255.0,
                1.0,
            )
            cr.fill()
            ix, iy = RING_PX, RING_PX
            iw, ih = max(1.0, aw - 2.0 * RING_PX), max(1.0, ah - 2.0 * RING_PX)
            rad = max(2.0, CARD_RADIUS_PX - RING_PX)
        else:
            ix, iy, iw, ih, rad = 0.0, 0.0, aw, ah, CARD_RADIUS_PX

        cr.save()
        _rounded_rect(cr, ix, iy, iw, ih, rad)
        if pixbuf is not None:
            cr.clip()
            pw = float(pixbuf.get_width())
            ph = float(pixbuf.get_height())
            if pw > 0.0 and ph > 0.0:
                scale = max(iw / pw, ih / ph)
                dw = pw * scale
                dh = ph * scale
                ox = ix + (iw - dw) / 2.0
                oy = iy + (ih - dh) / 2.0
                cr.translate(ox, oy)
                cr.scale(scale, scale)
                Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0.0, 0.0)
                cr.paint()
        else:
            cr.set_source_rgba(
                _EMPTY_BG.r / 255.0,
                _EMPTY_BG.g / 255.0,
                _EMPTY_BG.b / 255.0,
                1.0,
            )
            cr.fill_preserve()
            cr.set_source_rgba(
                theme.text.r / 255.0,
                theme.text.g / 255.0,
                theme.text.b / 255.0,
                0x18 / 255.0,
            )
            cr.fill()
            cx, cy = ix + iw / 2.0, iy + ih / 2.0
            cr.set_source_rgba(
                theme.subtext.r / 255.0,
                theme.subtext.g / 255.0,
                theme.subtext.b / 255.0,
                0.7,
            )
            cr.set_line_width(1.6)
            _rounded_rect(cr, cx - 10.0, cy - 7.0, 20.0, 14.0, 2.5)
            cr.stroke()
            cr.arc(cx - 4.0, cy - 2.0, 1.8, 0.0, math.tau)
            cr.fill()
        cr.restore()
        return False

    # --- Widget callbacks ---

    def _on_section_clicked(self, _button: Gtk.Button, section: Section) -> None:
        if section is self._section:
            return
        self._section = section
        self._section_picked = True
        self._trouble = None
        self._open_gen += 1
        with self._thumb_lock:
            self._thumb_queue.clear()
            self._thumb_queued.clear()
        self._scroll_start()
        self._look_section(section)
        self._refresh_ui()

    def _on_card_clicked(self, _button: Gtk.Button, pick: Pick) -> None:
        ref_path = next(
            (r.local_path for r in self._card_refs if r.pick == pick),
            None,
        )
        if self._changes.running is None and self._is_card_active(pick, ref_path):
            return
        self._trouble = None
        to_start = self._changes.click(pick)
        if to_start is not None:
            self._start_apply(to_start)
        self._sync_card_states()
        self._refresh_trouble()

    def _on_daily_toggled(self, switch: Gtk.Switch, active: bool) -> bool:
        if self._updating_ui:
            return False
        target_sec = self._section
        if _save_wallpapers_cfg(target_sec.value, active):
            self._daily = target_sec if active else None
            self._sync_daily_timer()
            switch.set_state(active)
            if hasattr(self.app, "reload_config"):
                self.app.reload_config()
            if active:
                self._daily_at = None
                self._maybe_run_daily(target_sec)
        else:
            self._trouble = "Couldn't save wallpaper setting."
            self._updating_ui = True
            try:
                old = self._daily is target_sec
                switch.set_active(old)
                switch.set_state(old)
            finally:
                self._updating_ui = False
        self._sync_header()
        self._refresh_trouble()
        return True

    def _on_retry_clicked(self, _button: Gtk.Button) -> None:
        shelf = self._shelf(self._section)
        shelf.looked = None
        self._trouble = None
        self._look_section(self._section)
        self._refresh_ui()

    def _on_strip_scroll_changed(self, _adj: Gtk.Adjustment) -> None:
        if self._is_open:
            self._queue_visible_thumbs()

    def _on_strip_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        adj = self._strip_scroll.get_hadjustment()
        if adj is None:
            return False
        delta = 0.0
        if event.direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            delta = -WHEEL_STEP_PX
        elif event.direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            delta = WHEEL_STEP_PX
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = event.get_scroll_deltas()
            if ok:
                primary = dx if abs(dx) > abs(dy) else dy
                delta = primary * WHEEL_STEP_PX
        if delta == 0.0:
            return False
        limit = max(0.0, adj.get_upper() - adj.get_page_size())
        adj.set_value(max(0.0, min(limit, adj.get_value() + delta)))
        return True
