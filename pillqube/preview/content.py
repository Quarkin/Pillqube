"""File classification, safe content loaders, PDF rendering, and shell helpers for Preview."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib

try:
    gi.require_version("Poppler", "0.18")
    from gi.repository import Poppler

    _HAS_POPPLER = True
except (ImportError, ValueError):
    Poppler = None  # type: ignore[assignment]
    _HAS_POPPLER = False

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 256 * 1024  # 256 KiB preview cap
MAX_SNIFF_BYTES = 2 * 1024 * 1024  # Only sniff unknown files <= 2 MiB
MAX_IMAGE_EDGE_PX = 2400
MAX_DIR_SCAN = 500
PROBE_TIMEOUT_S = 3.5
PDF_RENDER_TIMEOUT_S = 8.0

_IMAGE_EXTS: frozenset[str] = frozenset(
    (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".svg", ".ico", ".tif", ".tiff")
)
_GIF_EXTS: frozenset[str] = frozenset((".gif",))
_PDF_EXTS: frozenset[str] = frozenset((".pdf",))
_MEDIA_EXTS: frozenset[str] = frozenset(
    (
        ".mp3",
        ".flac",
        ".ogg",
        ".opus",
        ".m4a",
        ".wav",
        ".aac",
        ".wma",
        ".mp4",
        ".mkv",
        ".webm",
        ".avi",
        ".mov",
        ".m4v",
    )
)
_TEXT_EXTS: frozenset[str] = frozenset(
    (
        ".txt",
        ".md",
        ".rst",
        ".py",
        ".pyw",
        ".rs",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".conf",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".css",
        ".scss",
        ".html",
        ".htm",
        ".xml",
        ".csv",
        ".tsv",
        ".log",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".go",
        ".java",
        ".kt",
        ".sql",
        ".ics",
        ".desktop",
        ".service",
        ".diff",
        ".patch",
        ".tex",
        ".bib",
        ".env",
        ".gitignore",
        ".lock",
    )
)


class PreviewKind(str, Enum):
    IMAGE = "image"
    GIF = "gif"
    PDF = "pdf"
    TEXT = "text"
    MEDIA = "media"
    FOLDER = "folder"
    FILE = "file"
    MISSING = "missing"


@dataclass
class PreviewInfo:
    path: Path
    name: str
    parent_display: str
    kind: PreviewKind
    size_bytes: int = 0
    modified_str: str = ""
    mime_desc: str = ""
    icon_name: str = "text-x-generic-symbolic"
    subtitle: str = ""
    text: str = ""
    truncated: bool = False
    pixbuf: Optional[GdkPixbuf.Pixbuf] = None
    animation: Optional[GdkPixbuf.PixbufAnimation] = None
    pdf_pages: int = 0
    pdf_backend: str = ""  # "poppler" | "pdftoppm" | ""
    error: str = ""


def sanitize_path(raw: str | Path) -> Optional[Path]:
    text = str(raw).strip()
    if not text or "\x00" in text:
        return None
    try:
        return Path(text).expanduser().resolve(strict=False)
    except (OSError, ValueError):
        return None


def short_parent(path: Path) -> str:
    parent = str(path.parent)
    home = str(Path.home())
    if parent == home:
        return "~"
    if parent.startswith(home + os.sep):
        return "~" + parent[len(home) :]
    return parent


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    val = float(num_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if val < 100.0 else f"{val:.0f} {unit}"
    return f"{num_bytes} B"


def format_mtime(epoch_s: float) -> str:
    try:
        return datetime.fromtimestamp(epoch_s).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _looks_like_text(path: Path, size_bytes: int) -> bool:
    if size_bytes <= 0:
        return True
    if size_bytes > MAX_SNIFF_BYTES:
        return False
    try:
        with path.open("rb") as handle:
            sample = handle.read(4096)
    except OSError:
        return False
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def classify_path(path: Path, size_bytes: int) -> tuple[PreviewKind, str, str]:
    """Return ``(PreviewKind, mime_desc, fallback_icon_name)``."""
    if not path.exists():
        return (PreviewKind.MISSING, "Missing", "dialog-warning-symbolic")
    if path.is_dir():
        return (PreviewKind.FOLDER, "Folder", "folder-symbolic")

    ext = path.suffix.lower()
    ctype, _uncertain = Gio.content_type_guess(str(path), None)
    desc = Gio.content_type_get_description(ctype) if ctype else "File"

    if ext in _GIF_EXTS:
        return (PreviewKind.GIF, desc, "image-x-generic-symbolic")
    if ext in _IMAGE_EXTS:
        return (PreviewKind.IMAGE, desc, "image-x-generic-symbolic")
    if ext in _PDF_EXTS:
        return (PreviewKind.PDF, desc, "x-office-document-symbolic")
    if ext in _MEDIA_EXTS:
        return (PreviewKind.MEDIA, desc, "audio-x-generic-symbolic")
    if ext in _TEXT_EXTS or path.name.lower() in ("makefile", "dockerfile", "readme", "license"):
        return (PreviewKind.TEXT, desc, "text-x-generic-symbolic")

    if ctype:
        if ctype == "image/gif":
            return (PreviewKind.GIF, desc, "image-x-generic-symbolic")
        if ctype.startswith("image/"):
            return (PreviewKind.IMAGE, desc, "image-x-generic-symbolic")
        if ctype == "application/pdf":
            return (PreviewKind.PDF, desc, "x-office-document-symbolic")
        if ctype.startswith("text/"):
            return (PreviewKind.TEXT, desc, "text-x-generic-symbolic")
        if ctype.startswith("audio/") or ctype.startswith("video/"):
            icon = "video-x-generic-symbolic" if ctype.startswith("video/") else "audio-x-generic-symbolic"
            return (PreviewKind.MEDIA, desc, icon)

    if _looks_like_text(path, size_bytes):
        return (PreviewKind.TEXT, desc or "Plain text", "text-x-generic-symbolic")
    return (PreviewKind.FILE, desc, "text-x-generic-symbolic")


def _probe_folder_summary(path: Path) -> str:
    count = 0
    capped = False
    try:
        with os.scandir(path) as it:
            for _entry in it:
                count += 1
                if count >= MAX_DIR_SCAN:
                    capped = True
                    break
    except OSError:
        return "Unreadable folder"
    if count == 0:
        return "Empty folder"
    suffix = "+" if capped else ""
    label = "item" if count == 1 else "items"
    return f"{count}{suffix} {label}"


def _probe_media_summary(path: Path, size_bytes: int) -> str:
    parts = [format_size(size_bytes)]
    tool = shutil.which("ffprobe")
    if tool is None:
        return " · ".join(parts)
    try:
        proc = subprocess.run(
            [
                tool,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return " · ".join(parts)
        data = json.loads(proc.stdout)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return " · ".join(parts)

    fmt = data.get("format", {}) if isinstance(data, dict) else {}
    raw_dur = fmt.get("duration")
    if isinstance(raw_dur, str):
        try:
            parts.insert(0, _format_duration(float(raw_dur)))
        except ValueError:
            pass

    streams = data.get("streams", []) if isinstance(data, dict) else []
    if isinstance(streams, list):
        for st in streams:
            if not isinstance(st, dict):
                continue
            if st.get("codec_type") == "video":
                w = st.get("width")
                h = st.get("height")
                codec = st.get("codec_name")
                if isinstance(w, int) and isinstance(h, int):
                    parts.append(f"{w} × {h}")
                if isinstance(codec, str) and codec:
                    parts.append(codec.upper())
                break
        else:
            for st in streams:
                if isinstance(st, dict) and st.get("codec_type") == "audio":
                    codec = st.get("codec_name")
                    if isinstance(codec, str) and codec:
                        parts.append(codec.upper())
                    break
    return " · ".join(parts)


def _pdf_page_count_pdfinfo(path: Path) -> int:
    tool = shutil.which("pdfinfo")
    if tool is None:
        return 0
    try:
        proc = subprocess.run(
            [tool, str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return 0
    if proc.returncode != 0:
        return 0
    for line in proc.stdout.splitlines():
        if line.startswith("Pages:"):
            raw = line.split(":", 1)[1].strip()
            if raw.isdigit():
                return int(raw)
    return 0


def render_pdf_page_pdftoppm(
    path: Path,
    page_index: int,
    dpi: int = 130,
) -> Optional[GdkPixbuf.Pixbuf]:
    """Render one 0-based PDF page via ``pdftoppm`` into a temporary file."""
    tool = shutil.which("pdftoppm")
    if tool is None:
        return None
    page_num = max(1, int(page_index) + 1)
    safe_dpi = max(72, min(260, int(dpi)))
    try:
        with tempfile.TemporaryDirectory(prefix="pq-pdf-") as tmp_dir:
            prefix = os.path.join(tmp_dir, "page")
            proc = subprocess.run(
                [
                    tool,
                    "-png",
                    "-r",
                    str(safe_dpi),
                    "-f",
                    str(page_num),
                    "-l",
                    str(page_num),
                    "-singlefile",
                    str(path),
                    prefix,
                ],
                capture_output=True,
                timeout=PDF_RENDER_TIMEOUT_S,
                check=False,
            )
            png_path = prefix + ".png"
            if proc.returncode != 0 or not os.path.isfile(png_path):
                return None
            return GdkPixbuf.Pixbuf.new_from_file(png_path)
    except (subprocess.SubprocessError, OSError, GLib.Error):
        return None


def open_poppler_document(path: Path) -> tuple[Optional[object], str]:
    """Open a PDF with ``gi.repository.Poppler`` when available."""
    if not _HAS_POPPLER or Poppler is None:
        return (None, "")
    try:
        doc = Poppler.Document.new_from_file(path.as_uri(), None)
        return (doc, "")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "password" in msg.lower() or "encrypt" in msg.lower():
            return (None, "Password-protected PDF")
        return (None, "Could not open PDF")


def has_poppler() -> bool:
    return _HAS_POPPLER


def load_preview(path: Path) -> PreviewInfo:
    """Load preview metadata and initial content on a background worker thread."""
    name = path.name or str(path)
    parent = short_parent(path)
    try:
        st = path.stat()
        size_bytes = int(st.st_size)
        modified = format_mtime(st.st_mtime)
    except OSError:
        return PreviewInfo(
            path=path,
            name=name,
            parent_display=parent,
            kind=PreviewKind.MISSING,
            error="File not found or unreadable",
        )

    kind, mime_desc, icon_name = classify_path(path, size_bytes)
    info = PreviewInfo(
        path=path,
        name=name,
        parent_display=parent,
        kind=kind,
        size_bytes=size_bytes,
        modified_str=modified,
        mime_desc=mime_desc,
        icon_name=icon_name,
        subtitle=format_size(size_bytes),
    )

    if kind is PreviewKind.FOLDER:
        info.subtitle = _probe_folder_summary(path)
        return info

    if kind is PreviewKind.MEDIA:
        info.subtitle = _probe_media_summary(path, size_bytes)
        return info

    if kind is PreviewKind.GIF:
        try:
            anim = GdkPixbuf.PixbufAnimation.new_from_file(str(path))
            info.animation = anim
            info.subtitle = f"{anim.get_width()} × {anim.get_height()} · {format_size(size_bytes)}"
        except GLib.Error:
            info.kind = PreviewKind.FILE
            info.error = "Could not load animation"
        return info

    if kind is PreviewKind.IMAGE:
        try:
            fmt_info, orig_w, orig_h = GdkPixbuf.Pixbuf.get_file_info(str(path))
            if fmt_info is None or orig_w <= 0 or orig_h <= 0:
                raise GLib.Error("unrecognized image")
            if orig_w > MAX_IMAGE_EDGE_PX or orig_h > MAX_IMAGE_EDGE_PX:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    str(path), MAX_IMAGE_EDGE_PX, MAX_IMAGE_EDGE_PX, True
                )
            else:
                pb = GdkPixbuf.Pixbuf.new_from_file(str(path))
            oriented = pb.apply_embedded_orientation()
            if oriented is not None:
                pb = oriented
            info.pixbuf = pb
            info.subtitle = f"{orig_w} × {orig_h} · {format_size(size_bytes)}"
        except (GLib.Error, OSError):
            info.kind = PreviewKind.FILE
            info.error = "Could not decode image"
        return info

    if kind is PreviewKind.PDF:
        if _HAS_POPPLER:
            info.pdf_backend = "poppler"
        elif shutil.which("pdftoppm"):
            info.pdf_backend = "pdftoppm"
            info.pdf_pages = _pdf_page_count_pdfinfo(path)
        else:
            info.kind = PreviewKind.FILE
            info.error = "Install gir1.2-poppler-0.18 or poppler-utils to preview PDFs"
        return info

    if kind is PreviewKind.TEXT:
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_TEXT_BYTES + 1)
            info.truncated = len(raw) > MAX_TEXT_BYTES
            sample = raw[:MAX_TEXT_BYTES]
            if b"\x00" in sample[:4096]:
                info.kind = PreviewKind.FILE
                return info
            info.text = sample.decode("utf-8", errors="replace")
            if info.truncated:
                info.subtitle = f"First 256 KB of {format_size(size_bytes)}"
        except OSError:
            info.kind = PreviewKind.FILE
            info.error = "Could not read file"
        return info

    return info


def open_default(path: Path) -> bool:
    try:
        return bool(Gio.AppInfo.launch_default_for_uri(path.as_uri(), None))
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not open %s: %s", path, exc)
        return False


def reveal_in_file_manager(path: Path) -> None:
    try:
        file_uri = path.as_uri()
    except ValueError:
        return
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
            | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1",
            None,
        )
        proxy.call_sync(
            "ShowItems",
            GLib.Variant("(ass)", ([file_uri], "")),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return
    except GLib.Error:
        pass
    folder = path if path.is_dir() else path.parent
    try:
        Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not reveal %s: %s", path, exc)
