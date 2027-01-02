"""Tools panel: X11 screenshots with area picker and local file converter."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import importlib.util
import logging
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

import cairo

from pillqube.app import PopupKind
from pillqube.core import config as config_mod
from pillqube.core.config import Rgba
from pillqube.core.constants import PanelId, SCREENSHOTS_DIR
from pillqube.panels.base import BasePanel, run_background

logger = logging.getLogger(__name__)

# Layout & timing constants
SHOT_CARD_W_PX = 244
SHOWN_SHOTS = 2
THUMB_MAX_PX = 240
SHOT_WAIT_MS = 450
MAX_THUMB_SOURCE_BYTES = 20 * 1024 * 1024  # 20 MiB read cap
CMD_TIMEOUT_S = 300.0
LIBREOFFICE_SITE = "https://www.libreoffice.org/download/download-libreoffice/"

_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _norm_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm.startswith("//") and not norm.startswith("///"):
        return norm[1:]
    return norm


def _terminate_proc_group(proc: subprocess.Popen[Any]) -> None:
    """Stop a spawned subprocess and any child workers (e.g. soffice.bin)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        pass


def _run_cancellable_cmd(
    cmd: list[str],
    stop_event: threading.Event,
    *,
    timeout_s: float = CMD_TIMEOUT_S,
    cwd: Optional[str] = None,
) -> int:
    """Run ``cmd`` in its own session while polling ``stop_event`` and timeout."""
    deadline = time.monotonic() + timeout_s
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=cwd,
        start_new_session=True,
    )
    while True:
        if stop_event.is_set():
            _terminate_proc_group(proc)
            raise InterruptedError("cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            _terminate_proc_group(proc)
            raise TimeoutError("Conversion timed out")
        try:
            return proc.wait(timeout=min(0.2, remaining))
        except subprocess.TimeoutExpired:
            continue


# --- Domain enums & models ---


class Kind(str, Enum):
    PICTURE = "picture"
    SOUND = "sound"
    VIDEO = "video"
    DOCUMENT = "document"
    PDF = "pdf"
    SHEET = "sheet"
    SLIDES = "slides"

    @property
    def is_document(self) -> bool:
        return self in (Kind.DOCUMENT, Kind.PDF, Kind.SHEET, Kind.SLIDES)


class To(str, Enum):
    PNG = "png"
    JPG = "jpg"
    WEBP = "webp"
    BMP = "bmp"
    PDF = "pdf"
    MP3 = "mp3"
    WAV = "wav"
    FLAC = "flac"
    OGG = "ogg"
    M4A = "m4a"
    MP4 = "mp4"
    MKV = "mkv"
    WEBM = "webm"
    GIF = "gif"
    DOCX = "docx"
    ODT = "odt"
    TXT = "txt"
    XLSX = "xlsx"
    ODS = "ods"
    CSV = "csv"
    PPTX = "pptx"
    ODP = "odp"

    @property
    def ext(self) -> str:
        return self.value

    @property
    def label(self) -> str:
        return {
            To.PNG: "PNG",
            To.JPG: "JPG",
            To.WEBP: "WebP",
            To.BMP: "BMP",
            To.PDF: "PDF",
            To.MP3: "MP3",
            To.WAV: "WAV",
            To.FLAC: "FLAC",
            To.OGG: "OGG",
            To.M4A: "M4A",
            To.MP4: "MP4",
            To.MKV: "MKV",
            To.WEBM: "WebM",
            To.GIF: "GIF",
            To.DOCX: "DOCX",
            To.ODT: "ODT",
            To.TXT: "TXT",
            To.XLSX: "XLSX",
            To.ODS: "ODS",
            To.CSV: "CSV",
            To.PPTX: "PPTX",
            To.ODP: "ODP",
        }[self]


_EXT_KIND: dict[str, Kind] = {
    ".png": Kind.PICTURE,
    ".jpg": Kind.PICTURE,
    ".jpeg": Kind.PICTURE,
    ".webp": Kind.PICTURE,
    ".bmp": Kind.PICTURE,
    ".gif": Kind.PICTURE,
    ".tif": Kind.PICTURE,
    ".tiff": Kind.PICTURE,
    ".svg": Kind.PICTURE,
    ".mp3": Kind.SOUND,
    ".wav": Kind.SOUND,
    ".flac": Kind.SOUND,
    ".ogg": Kind.SOUND,
    ".m4a": Kind.SOUND,
    ".aac": Kind.SOUND,
    ".opus": Kind.SOUND,
    ".wma": Kind.SOUND,
    ".mp4": Kind.VIDEO,
    ".mkv": Kind.VIDEO,
    ".webm": Kind.VIDEO,
    ".avi": Kind.VIDEO,
    ".mov": Kind.VIDEO,
    ".m4v": Kind.VIDEO,
    ".wmv": Kind.VIDEO,
    ".flv": Kind.VIDEO,
    ".doc": Kind.DOCUMENT,
    ".docx": Kind.DOCUMENT,
    ".odt": Kind.DOCUMENT,
    ".rtf": Kind.DOCUMENT,
    ".txt": Kind.DOCUMENT,
    ".md": Kind.DOCUMENT,
    ".pdf": Kind.PDF,
    ".xls": Kind.SHEET,
    ".xlsx": Kind.SHEET,
    ".ods": Kind.SHEET,
    ".csv": Kind.SHEET,
    ".tsv": Kind.SHEET,
    ".ppt": Kind.SLIDES,
    ".pptx": Kind.SLIDES,
    ".odp": Kind.SLIDES,
}

_EXT_NORM: dict[str, str] = {
    "jpeg": "jpg",
    "tif": "tiff",
}

_SHOT_EXTS: frozenset[str] = frozenset((".png", ".jpg", ".jpeg", ".webp"))


@dataclass(frozen=True)
class Outcome:
    made: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    stopped: bool = False
    why: str = ""


class _WorkState(str, Enum):
    EMPTY = "empty"
    READY = "ready"
    RUNNING = "running"
    DONE = "done"


@dataclass
class _ConverterWork:
    state: _WorkState = _WorkState.EMPTY
    kind: Optional[Kind] = None
    files: list[str] = field(default_factory=list)
    job_id: int = 0
    target: Optional[To] = None
    part: float = 0.0
    stop_event: Optional[threading.Event] = None
    outcome: Optional[Outcome] = None


# --- Pure helpers ---


def _file_name(path: str) -> str:
    return Path(path).name or path


def format_hotkey(raw: str) -> str:
    if not raw or raw.strip().lower() == "off":
        return ""
    mapping = {
        "ctrl": "Ctrl",
        "alt": "Alt",
        "shift": "Shift",
        "super": "Super",
        "printscreen": "PrintScreen",
        "print": "PrintScreen",
    }
    parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
    return "+".join(mapping.get(p, p.capitalize()) for p in parts)


def together(files: list[str]) -> Optional[tuple[Kind, list[str]]]:
    """Return ``(kind, valid_unique_files)`` when all files share one convertible kind."""
    valid: list[str] = []
    seen: set[str] = set()
    chosen_kind: Optional[Kind] = None
    for raw in files:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            continue
        norm = _norm_path(raw)
        if not os.path.isabs(norm):
            continue
        try:
            st = os.stat(norm)
            if not stat.S_ISREG(st.st_mode):
                continue
        except OSError:
            continue
        kind = _EXT_KIND.get(Path(norm).suffix.lower())
        if kind is None:
            return None
        if chosen_kind is None:
            chosen_kind = kind
        elif kind is not chosen_kind:
            return None
        if norm not in seen:
            seen.add(norm)
            valid.append(norm)
    if chosen_kind is None or not valid:
        return None
    return (chosen_kind, valid)


def called(kind: Kind, files: list[str]) -> str:
    if len(files) == 1:
        return _file_name(files[0])
    count = len(files)
    plural = {
        Kind.PICTURE: f"{count} pictures",
        Kind.SOUND: f"{count} sound files",
        Kind.VIDEO: f"{count} videos",
        Kind.DOCUMENT: f"{count} documents",
        Kind.PDF: f"{count} PDFs",
        Kind.SHEET: f"{count} spreadsheets",
        Kind.SLIDES: f"{count} presentations",
    }
    return plural[kind]


def made_text(made: list[str]) -> str:
    if len(made) == 1:
        return f"Saved as {_file_name(made[0])}"
    return f"{len(made)} files saved"


def rest_text(outcome: Outcome) -> str:
    if not outcome.failed:
        if outcome.stopped:
            return "Stopped; the rest wasn't converted"
        return "Next to the original, which is unchanged"
    if len(outcome.failed) == 1:
        return f"Not converted: {_file_name(outcome.failed[0])}"
    return f"Not converted: {_file_name(outcome.failed[0])} and {len(outcome.failed) - 1} more"


def _unique_out_path(src: Path, target_ext: str) -> Path:
    """Choose a non-colliding sibling output path so originals are never overwritten."""
    ext = target_ext.lstrip(".")
    candidate = src.with_name(f"{src.stem}.{ext}")
    if not candidate.exists() and _norm_path(str(candidate)) != _norm_path(str(src)):
        return candidate
    for idx in range(2, 10_000):
        numbered = src.with_name(f"{src.stem} ({idx}).{ext}")
        if not numbered.exists():
            return numbered
    return src.with_name(f"{src.stem}-{int(time.time())}.{ext}")


def _uris_to_local_paths(uris: list[str]) -> list[str]:
    paths: list[str] = []
    for uri in uris:
        parsed = urlparse(uri.strip())
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            continue
        raw = url2pathname(parsed.path)
        if not raw or "\x00" in raw or not os.path.isabs(raw):
            continue
        paths.append(_norm_path(raw))
    return paths


def _reveal_in_file_manager(path: str) -> None:
    if not os.path.isabs(path) or "\x00" in path:
        return
    try:
        file_uri = Path(path).as_uri()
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
    folder = Path(path) if os.path.isdir(path) else Path(path).parent
    try:
        Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
    except (GLib.Error, ValueError) as exc:
        logger.debug("could not open folder for %s: %s", path, exc)


def _open_uri(uri: str) -> None:
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error as exc:
        logger.debug("could not open %s: %s", uri, exc)


# --- Tool availability probes ---


def _find_libreoffice() -> Optional[str]:
    return shutil.which("libreoffice") or shutil.which("soffice")


def _find_ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def _find_ffprobe() -> Optional[str]:
    return shutil.which("ffprobe")


def _find_pdftoppm() -> Optional[str]:
    return shutil.which("pdftoppm")


def _find_pdftotext() -> Optional[str]:
    return shutil.which("pdftotext")


def _has_pillow() -> bool:
    try:
        return importlib.util.find_spec("PIL") is not None
    except (ImportError, ValueError):
        return False


def available_offers(kind: Kind, files: list[str]) -> list[To]:
    has_lo = _find_libreoffice() is not None
    has_ff = _find_ffmpeg() is not None
    has_pil = _has_pillow()
    has_ppm = _find_pdftoppm() is not None
    has_txt = _find_pdftotext() is not None

    if kind is Kind.PICTURE:
        targets = [To.PNG, To.JPG, To.BMP, To.PDF]
        if has_pil or has_ff:
            targets.insert(2, To.WEBP)
    elif kind is Kind.SOUND:
        targets = [To.MP3, To.WAV, To.FLAC, To.OGG, To.M4A] if has_ff else []
    elif kind is Kind.VIDEO:
        targets = [To.MP4, To.MKV, To.WEBM, To.GIF, To.MP3] if has_ff else []
    elif kind is Kind.DOCUMENT:
        targets = [To.PDF, To.DOCX, To.ODT, To.TXT] if has_lo else []
    elif kind is Kind.PDF:
        targets = []
        if has_ppm:
            targets.append(To.PNG)
        if has_txt or has_lo:
            targets.append(To.TXT)
        if has_lo:
            targets.extend((To.DOCX, To.ODT))
    elif kind is Kind.SHEET:
        targets = [To.PDF, To.XLSX, To.ODS, To.CSV] if has_lo else []
    else:  # Kind.SLIDES
        targets = [To.PDF, To.PPTX, To.ODP] if has_lo else []

    if len(files) == 1:
        raw_ext = Path(files[0]).suffix.lstrip(".").lower()
        src_ext = _EXT_NORM.get(raw_ext, raw_ext)
        targets = [t for t in targets if t.ext != src_ext]
    return targets


# --- Conversion workers ---


def _flatten_pixbuf_rgb(pixbuf: GdkPixbuf.Pixbuf) -> GdkPixbuf.Pixbuf:
    oriented = pixbuf.apply_embedded_orientation()
    src = oriented if oriented is not None else pixbuf
    if not src.get_has_alpha():
        return src
    w, h = src.get_width(), src.get_height()
    bg = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    if bg is None:
        return src
    bg.fill(0xFFFFFFFF)
    src.composite(
        bg,
        0,
        0,
        w,
        h,
        0.0,
        0.0,
        1.0,
        1.0,
        GdkPixbuf.InterpType.NEAREST,
        255,
    )
    return bg


def _pil_to_rgb(img: Any) -> Any:
    """Apply EXIF orientation and flatten alpha/palette modes cleanly onto white RGB."""
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "PA", "RGBa") or (
        img.mode == "P" and "transparency" in img.info
    ):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if img.mode == "RGB":
        return img.copy()
    return img.convert("RGB")


def _pixbuf_to_pil(pixbuf: GdkPixbuf.Pixbuf) -> Any:
    from PIL import Image

    oriented = pixbuf.apply_embedded_orientation()
    src = oriented if oriented is not None else pixbuf
    mode = "RGBA" if src.get_has_alpha() else "RGB"
    return Image.frombytes(
        mode,
        (src.get_width(), src.get_height()),
        src.get_pixels(),
        "raw",
        mode,
        src.get_rowstride(),
    )


def _load_pil_image(src: Path) -> Any:
    from PIL import Image

    if src.suffix.lower() == ".svg":
        pb = GdkPixbuf.Pixbuf.new_from_file(str(src))
        if pb is None:
            raise RuntimeError("Could not read SVG image")
        return _pixbuf_to_pil(pb)
    with Image.open(src) as img:
        img.load()
        return img.copy()


def _convert_picture_single(
    src: Path,
    target: To,
    stop_event: threading.Event,
) -> Path:
    src = Path(os.path.abspath(src))
    dest = _unique_out_path(src, target.ext)
    is_svg = src.suffix.lower() == ".svg"

    if target is To.WEBP:
        if _has_pillow():
            from PIL import ImageOps

            img = _load_pil_image(src)
            try:
                img = ImageOps.exif_transpose(img)
                img.save(dest, format="WEBP", quality=90)
            finally:
                img.close()
            return dest
        ffmpeg = _find_ffmpeg()
        if ffmpeg is None:
            raise RuntimeError("WebP needs Pillow or ffmpeg")
        if is_svg:
            with tempfile.TemporaryDirectory(prefix="pillqube-svg-") as tmp_str:
                tmp_png = Path(tmp_str) / "in.png"
                pb = GdkPixbuf.Pixbuf.new_from_file(str(src))
                if pb is None:
                    raise RuntimeError("Could not read SVG image")
                pb.savev(str(tmp_png), "png", [], [])
                ret = _run_cancellable_cmd(
                    [ffmpeg, "-y", "-nostats", "-loglevel", "error", "-i", str(tmp_png), str(dest)],
                    stop_event,
                )
        else:
            ret = _run_cancellable_cmd(
                [ffmpeg, "-y", "-nostats", "-loglevel", "error", "-i", str(src), str(dest)],
                stop_event,
            )
        if ret != 0 or not dest.exists():
            dest.unlink(missing_ok=True)
            raise RuntimeError("ffmpeg could not write WebP")
        return dest

    if target is To.PDF:
        return _convert_pictures_to_pdf([src], dest)

    if _has_pillow():
        from PIL import ImageOps

        img = _load_pil_image(src)
        try:
            if target is To.JPG:
                rgb = _pil_to_rgb(img)
                try:
                    rgb.save(dest, format="JPEG", quality=92)
                finally:
                    rgb.close()
            elif target is To.PNG:
                img = ImageOps.exif_transpose(img)
                img.save(dest, format="PNG")
            elif target is To.BMP:
                rgb = _pil_to_rgb(img)
                try:
                    rgb.save(dest, format="BMP")
                finally:
                    rgb.close()
            else:
                raise RuntimeError(f"Unsupported format: {target.label}")
        finally:
            img.close()
        return dest

    pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(src))
    if pixbuf is None:
        raise RuntimeError("Could not read image")
    oriented = pixbuf.apply_embedded_orientation()
    src_pb = oriented if oriented is not None else pixbuf
    if target is To.JPG:
        _flatten_pixbuf_rgb(src_pb).savev(str(dest), "jpeg", ["quality"], ["92"])
    elif target is To.PNG:
        src_pb.savev(str(dest), "png", [], [])
    elif target is To.BMP:
        _flatten_pixbuf_rgb(src_pb).savev(str(dest), "bmp", [], [])
    else:
        raise RuntimeError(f"Unsupported format: {target.label}")
    return dest


def _convert_pictures_to_pdf(sources: list[Path], dest: Path) -> Path:
    if _has_pillow():
        pages: list[Any] = []
        try:
            for src in sources:
                raw_img = _load_pil_image(Path(os.path.abspath(src)))
                try:
                    pages.append(_pil_to_rgb(raw_img))
                finally:
                    raw_img.close()
            if not pages:
                raise RuntimeError("No readable images")
            pages[0].save(
                dest,
                format="PDF",
                save_all=True,
                append_images=pages[1:],
            )
            return dest
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        finally:
            for page in pages:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass

    pixbufs: list[GdkPixbuf.Pixbuf] = []
    for src in sources:
        pb = GdkPixbuf.Pixbuf.new_from_file(str(src))
        if pb is not None:
            oriented = pb.apply_embedded_orientation()
            pixbufs.append(oriented if oriented is not None else pb)
    if not pixbufs:
        raise RuntimeError("No readable images")

    surface = cairo.PDFSurface(
        str(dest),
        pixbufs[0].get_width() * 0.75,
        pixbufs[0].get_height() * 0.75,
    )
    cr = cairo.Context(surface)
    try:
        for idx, pb in enumerate(pixbufs):
            w_pt = pb.get_width() * 0.75
            h_pt = pb.get_height() * 0.75
            if idx > 0:
                surface.set_size(w_pt, h_pt)
            cr.save()
            cr.scale(0.75, 0.75)
            Gdk.cairo_set_source_pixbuf(cr, pb, 0.0, 0.0)
            cr.paint()
            cr.restore()
            cr.show_page()
        surface.finish()
        return dest
    except Exception:
        surface.finish()
        dest.unlink(missing_ok=True)
        raise


def _media_duration_s(src: Path) -> float:
    ffprobe = _find_ffprobe()
    if ffprobe is None:
        return 0.0
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(src),
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and raw:
            val = float(raw)
            return max(0.0, val) if math.isfinite(val) else 0.0
    except (subprocess.SubprocessError, ValueError, OSError):
        pass
    return 0.0


def _convert_media_ffmpeg(
    src: Path,
    target: To,
    stop_event: threading.Event,
    on_file_progress: Callable[[float], None],
) -> Path:
    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        raise RuntimeError("Needs ffmpeg (free)")

    src = Path(os.path.abspath(src))
    dest = _unique_out_path(src, target.ext)
    duration_s = _media_duration_s(src)

    codec_args: dict[To, list[str]] = {
        To.MP3: ["-vn", "-c:a", "libmp3lame", "-q:a", "2"],
        To.WAV: ["-vn", "-c:a", "pcm_s16le"],
        To.FLAC: ["-vn", "-c:a", "flac"],
        To.OGG: ["-vn", "-c:a", "libvorbis", "-q:a", "5"],
        To.M4A: ["-vn", "-c:a", "aac", "-b:a", "192k"],
        To.MP4: [
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-sn",
            "-movflags",
            "+faststart",
        ],
        To.MKV: [
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
        ],
        To.WEBM: [
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libvpx-vp9",
            "-crf",
            "32",
            "-b:v",
            "0",
            "-c:a",
            "libopus",
            "-b:a",
            "128k",
            "-sn",
        ],
        To.GIF: ["-an", "-vf", "fps=12,scale='min(640,iw)':-1:flags=lanczos"],
    }
    args = codec_args.get(target)
    if args is None:
        raise RuntimeError(f"Unsupported format: {target.label}")

    cmd = [
        ffmpeg,
        "-y",
        "-nostats",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-i",
        str(src),
        *args,
        str(dest),
    ]
    deadline = time.monotonic() + CMD_TIMEOUT_S
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    buf = bytearray()
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        eof = False
        while not eof:
            if stop_event.is_set():
                _terminate_proc_group(proc)
                dest.unlink(missing_ok=True)
                raise InterruptedError("cancelled")
            if time.monotonic() >= deadline:
                _terminate_proc_group(proc)
                dest.unlink(missing_ok=True)
                raise TimeoutError("Conversion timed out")
            readable, _w, _e = select.select([fd], [], [], 0.2)
            if not readable:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                eof = True
                continue
            buf.extend(chunk)
            while True:
                nl = buf.find(b"\n")
                if nl == -1:
                    break
                line = bytes(buf[:nl]).decode("ascii", errors="ignore").strip()
                del buf[: nl + 1]
                if duration_s > 0.0 and line.startswith("out_time_us="):
                    raw_us = line.split("=", 1)[1].strip()
                    if _ASCII_DIGITS_RE.fullmatch(raw_us):
                        cur_s = int(raw_us) / 1_000_000.0
                        on_file_progress(min(0.99, cur_s / duration_s))

        remaining = max(0.2, deadline - time.monotonic())
        ret = proc.wait(timeout=remaining)
    except (InterruptedError, TimeoutError):
        raise
    except Exception:
        _terminate_proc_group(proc)
        dest.unlink(missing_ok=True)
        raise

    if ret != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg couldn't convert this file")
    on_file_progress(1.0)
    return dest


def _convert_document_libreoffice(
    src: Path,
    kind: Kind,
    target: To,
    stop_event: threading.Event,
) -> Path:
    lo = _find_libreoffice()
    if lo is None:
        raise RuntimeError("Needs LibreOffice (free)")

    src = Path(os.path.abspath(src))
    with tempfile.TemporaryDirectory(prefix="pillqube-lo-") as tmp_str:
        tmp_dir = Path(tmp_str)
        in_dir = tmp_dir / "in"
        out_dir = tmp_dir / "out"
        in_dir.mkdir()
        out_dir.mkdir()

        # Always convert from an isolated copy so the original file is never locked or modified.
        safe_name = f"input{src.suffix.lower()}" if src.name.startswith("-") else src.name
        work_src = in_dir / safe_name
        shutil.copy2(src, work_src)

        profile_uri = (tmp_dir / "profile").as_uri()
        cmd = [
            lo,
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_uri}",
        ]
        if kind is Kind.PDF:
            cmd.append("--infilter=writer_pdf_import")
        cmd.extend(["--convert-to", target.ext, "--outdir", str(out_dir), str(work_src)])

        ret = _run_cancellable_cmd(cmd, stop_event, timeout_s=CMD_TIMEOUT_S)
        if ret != 0:
            raise RuntimeError("LibreOffice couldn't convert this file")

        expected = out_dir / f"{work_src.stem}.{target.ext}"
        if expected.is_file():
            produced = expected
        else:
            matches = [
                p
                for p in out_dir.iterdir()
                if p.is_file() and p.suffix.lower() == f".{target.ext}"
            ]
            if not matches:
                raise RuntimeError("LibreOffice produced no output file")
            produced = matches[0]

        dest = _unique_out_path(src, target.ext)
        shutil.move(str(produced), str(dest))
        return dest


def _convert_pdf_to_png(src: Path, stop_event: threading.Event) -> list[Path]:
    ppm = _find_pdftoppm()
    if ppm is None:
        raise RuntimeError("Needs pdftoppm (poppler-utils)")

    src = Path(os.path.abspath(src))
    with tempfile.TemporaryDirectory(prefix="pillqube-pdf-") as tmp_str:
        tmp_dir = Path(tmp_str)
        prefix = tmp_dir / "page"
        ret = _run_cancellable_cmd(
            [ppm, "-png", "-r", "150", str(src), str(prefix)],
            stop_event,
            timeout_s=CMD_TIMEOUT_S,
        )
        if ret != 0:
            raise RuntimeError("Could not render PDF pages")

        def _page_sort_key(path: Path) -> tuple[int, str]:
            tail = path.stem.rsplit("-", 1)[-1]
            return (int(tail), path.name) if _ASCII_DIGITS_RE.fullmatch(tail) else (0, path.name)

        pages = sorted(tmp_dir.glob("page-*.png"), key=_page_sort_key)
        if not pages:
            raise RuntimeError("No PDF pages found")

        saved: list[Path] = []
        if len(pages) == 1:
            dest = _unique_out_path(src, "png")
            shutil.move(str(pages[0]), str(dest))
            saved.append(dest)
        else:
            for idx, page in enumerate(pages, start=1):
                dest = _unique_out_path(src.with_name(f"{src.stem}-{idx}.png"), "png")
                shutil.move(str(page), str(dest))
                saved.append(dest)
        return saved


def _convert_pdf_to_txt(src: Path, stop_event: threading.Event) -> Path:
    pdftotext = _find_pdftotext()
    if pdftotext is None:
        return _convert_document_libreoffice(src, Kind.PDF, To.TXT, stop_event)

    src = Path(os.path.abspath(src))
    dest = _unique_out_path(src, "txt")
    ret = _run_cancellable_cmd(
        [pdftotext, str(src), str(dest)],
        stop_event,
        timeout_s=CMD_TIMEOUT_S,
    )
    if ret != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise RuntimeError("Could not extract text from PDF")
    return dest


# --- Screenshot capture & thumbnails ---


def _save_screenshot_atomic(pixbuf: GdkPixbuf.Pixbuf) -> Path:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    base = SCREENSHOTS_DIR / f"Screenshot {stamp}.png"
    target = _unique_out_path(base, "png") if base.exists() else base
    fd, tmp_name = tempfile.mkstemp(
        dir=str(SCREENSHOTS_DIR), prefix=".pq-shot-", suffix=".png"
    )
    os.close(fd)
    try:
        pixbuf.savev(tmp_name, "png", [], [])
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _grab_root_pixbuf() -> Optional[GdkPixbuf.Pixbuf]:
    root = Gdk.get_default_root_window()
    if root is None:
        return None
    w, h = root.get_width(), root.get_height()
    if w <= 0 or h <= 0:
        return None
    try:
        return Gdk.pixbuf_get_from_window(root, 0, 0, w, h)
    except Exception as exc:  # noqa: BLE001
        logger.debug("root screenshot capture failed: %s", exc)
        return None


def _grab_current_monitor_pixbuf() -> Optional[GdkPixbuf.Pixbuf]:
    display = Gdk.Display.get_default()
    root = Gdk.get_default_root_window()
    if display is None or root is None:
        return None
    rw, rh = root.get_width(), root.get_height()
    mon = None
    seat = display.get_default_seat()
    if seat is not None and seat.get_pointer() is not None:
        _scr, px, py = seat.get_pointer().get_position()
        mon = display.get_monitor_at_point(int(px), int(py))
    if mon is None:
        mon = display.get_primary_monitor() or (
            display.get_monitor(0) if display.get_n_monitors() > 0 else None
        )
    if mon is None:
        return _grab_root_pixbuf()
    geo = mon.get_geometry()
    x = max(0, min(rw - 1, geo.x))
    y = max(0, min(rh - 1, geo.y))
    w = max(1, min(rw - x, geo.width))
    h = max(1, min(rh - y, geo.height))
    try:
        return Gdk.pixbuf_get_from_window(root, x, y, w, h)
    except Exception as exc:  # noqa: BLE001
        logger.debug("monitor screenshot capture failed: %s", exc)
        return None


def _decode_thumb(raw_bytes: bytes, target_px: int = THUMB_MAX_PX) -> Optional[GdkPixbuf.Pixbuf]:
    if not raw_bytes:
        return None
    loader = GdkPixbuf.PixbufLoader()
    closed = False

    def _on_size(ldr: GdkPixbuf.PixbufLoader, w: int, h: int) -> None:
        if w <= 0 or h <= 0 or (w <= target_px and h <= target_px):
            return
        scale = min(target_px / float(w), target_px / float(h))
        ldr.set_size(max(1, int(round(w * scale))), max(1, int(round(h * scale))))

    loader.connect("size-prepared", _on_size)
    try:
        loader.write(raw_bytes)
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


def _load_recent_shot_thumbs(limit: int = SHOWN_SHOTS) -> list[tuple[Path, GdkPixbuf.Pixbuf]]:
    """Background worker: read bounded image bytes and decode compact thumbnails off UI thread."""
    if not SCREENSHOTS_DIR.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    try:
        for entry in SCREENSHOTS_DIR.iterdir():
            if entry.name.startswith(".") or entry.suffix.lower() not in _SHOT_EXTS:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_THUMB_SOURCE_BYTES:
                candidates.append((st.st_mtime, entry))
    except OSError:
        return []

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    out: list[tuple[Path, GdkPixbuf.Pixbuf]] = []
    for _mtime, path in candidates[: limit * 3]:
        if len(out) >= limit:
            break
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_THUMB_SOURCE_BYTES + 1)
            if not raw or len(raw) > MAX_THUMB_SOURCE_BYTES:
                continue
        except OSError:
            continue
        thumb = _decode_thumb(raw, THUMB_MAX_PX)
        if thumb is not None:
            out.append((path, thumb))
    return out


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


# --- Frozen-screen drag selector for Area screenshots ---


class _AreaPickerWindow(Gtk.Window):
    """Fullscreen overlay letting the user drag a capture rectangle over a frozen snapshot."""

    def __init__(
        self,
        snapshot: GdkPixbuf.Pixbuf,
        accent: Rgba,
        on_done: Callable[[Optional[GdkPixbuf.Pixbuf]], None],
    ) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self._snapshot = snapshot
        self._accent = accent
        self._on_done = on_done
        self._finished = False
        self._dragging = False
        self._start: tuple[float, float] = (0.0, 0.0)
        self._cur: tuple[float, float] = (0.0, 0.0)

        w, h = snapshot.get_width(), snapshot.get_height()
        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.stick()
        self.set_app_paintable(True)
        self.move(0, 0)
        self.set_default_size(w, h)
        self.resize(w, h)

        display = Gdk.Display.get_default()
        if display is not None and display.get_n_monitors() == 1:
            self.fullscreen()

        self._canvas = Gtk.DrawingArea()
        self._canvas.set_size_request(w, h)
        self._canvas.set_can_focus(True)
        self._canvas.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
        )
        self._canvas.connect("draw", self._on_draw)
        self._canvas.connect("button-press-event", self._on_press)
        self._canvas.connect("motion-notify-event", self._on_motion)
        self._canvas.connect("button-release-event", self._on_release)
        self.connect("key-press-event", self._on_key_press)
        self.connect("realize", self._on_realize)
        self.connect("destroy", self._on_destroyed)
        self.add(self._canvas)
        self.show_all()
        self._canvas.grab_focus()
        self.present()

    def _on_realize(self, _widget: Gtk.Widget) -> None:
        gdk_win = self.get_window()
        display = self.get_display()
        if gdk_win is not None and display is not None:
            cursor = Gdk.Cursor.new_from_name(display, "crosshair")
            if cursor is not None:
                gdk_win.set_cursor(cursor)

    def _selection_rect_widget(self) -> tuple[float, float, float, float]:
        aw = float(max(1, self._canvas.get_allocated_width()))
        ah = float(max(1, self._canvas.get_allocated_height()))
        x0 = max(0.0, min(aw, min(self._start[0], self._cur[0])))
        y0 = max(0.0, min(ah, min(self._start[1], self._cur[1])))
        x1 = max(0.0, min(aw, max(self._start[0], self._cur[0])))
        y1 = max(0.0, min(ah, max(self._start[1], self._cur[1])))
        return (x0, y0, x1 - x0, y1 - y0)

    def _selection_rect_pixbuf(self) -> tuple[int, int, int, int]:
        aw = float(max(1, self._canvas.get_allocated_width()))
        ah = float(max(1, self._canvas.get_allocated_height()))
        pw, ph = self._snapshot.get_width(), self._snapshot.get_height()
        sx = float(pw) / aw
        sy = float(ph) / ah
        wx, wy, ww, wh = self._selection_rect_widget()
        x0 = max(0, min(pw, int(round(wx * sx))))
        y0 = max(0, min(ph, int(round(wy * sy))))
        x1 = max(0, min(pw, int(round((wx + ww) * sx))))
        y1 = max(0, min(ph, int(round((wy + wh) * sy))))
        return (x0, y0, x1 - x0, y1 - y0)

    def _finish(
        self,
        result: Optional[GdkPixbuf.Pixbuf],
        *,
        from_destroy: bool = False,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        callback = self._on_done
        if not from_destroy:
            self.destroy()
        callback(result)

    def cancel(self) -> None:
        self._finish(None)

    def _on_destroyed(self, _widget: Gtk.Widget) -> None:
        self._finish(None, from_destroy=True)

    def _paint_snapshot(self, cr: cairo.Context, aw: float, ah: float) -> None:
        pw = float(self._snapshot.get_width())
        ph = float(self._snapshot.get_height())
        if pw <= 0.0 or ph <= 0.0:
            return
        cr.save()
        cr.scale(aw / pw, ah / ph)
        Gdk.cairo_set_source_pixbuf(cr, self._snapshot, 0.0, 0.0)
        cr.paint()
        cr.restore()

    def _on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
        aw = float(max(1, widget.get_allocated_width()))
        ah = float(max(1, widget.get_allocated_height()))
        self._paint_snapshot(cr, aw, ah)

        # Dimmed veil over the entire snapshot
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.42)
        cr.rectangle(0.0, 0.0, aw, ah)
        cr.fill()

        if self._dragging:
            wx, wy, ww, wh = self._selection_rect_widget()
            px, py, pw, ph = self._selection_rect_pixbuf()
            if ww > 0.0 and wh > 0.0:
                cr.save()
                cr.rectangle(wx, wy, ww, wh)
                cr.clip()
                self._paint_snapshot(cr, aw, ah)
                cr.restore()

                cr.set_source_rgba(
                    self._accent.r / 255.0,
                    self._accent.g / 255.0,
                    self._accent.b / 255.0,
                    1.0,
                )
                cr.set_line_width(2.0)
                cr.rectangle(wx + 1.0, wy + 1.0, max(0.0, ww - 2.0), max(0.0, wh - 2.0))
                cr.stroke()

                label = f"{pw} × {ph}"
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(12.0)
                ext = cr.text_extents(label)
                bw = ext.x_advance + 14.0
                bh = 22.0
                bx = max(6.0, min(aw - bw - 6.0, wx))
                by = wy - bh - 6.0
                if by < 6.0:
                    by = min(ah - bh - 6.0, wy + 6.0)
                _rounded_rect(cr, bx, by, bw, bh, 6.0)
                cr.set_source_rgba(0.08, 0.08, 0.10, 0.85)
                cr.fill()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
                cr.move_to(bx + 7.0, by + 15.0)
                cr.show_text(label)
        else:
            msg = "Drag to select an area  ·  Esc to cancel"
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(14.0)
            ext = cr.text_extents(msg)
            bw = ext.x_advance + 28.0
            bh = 34.0
            bx = (aw - bw) / 2.0
            by = 48.0
            _rounded_rect(cr, bx, by, bw, bh, 17.0)
            cr.set_source_rgba(0.08, 0.08, 0.10, 0.82)
            cr.fill()
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
            cr.move_to(bx + 14.0, by + 22.0)
            cr.show_text(msg)
        return False

    def _on_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            self._finish(None)
            return True
        return False

    def _on_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 3:
            self._finish(None)
            return True
        if event.button == 1:
            self._dragging = True
            self._start = (event.x, event.y)
            self._cur = (event.x, event.y)
            self._canvas.queue_draw()
            return True
        return False

    def _on_motion(self, _widget: Gtk.Widget, event: Gdk.EventMotion) -> bool:
        if not self._dragging:
            return False
        self._cur = (event.x, event.y)
        self._canvas.queue_draw()
        return True

    def _on_release(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button != 1 or not self._dragging:
            return False
        self._cur = (event.x, event.y)
        x, y, w, h = self._selection_rect_pixbuf()
        if w >= 4 and h >= 4:
            cropped = self._snapshot.new_subpixbuf(x, y, w, h).copy()
            self._finish(cropped)
        else:
            self._finish(None)
        return True


# --- Tools Panel ---


class ToolsPanel(BasePanel):
    """GTK 3 Tools tab with screenshots at the left and file conversion at the right."""

    panel_id = PanelId.TOOLS

    def __init__(self, app_ctx: Any) -> None:
        super().__init__(app_ctx)
        self._shots: list[tuple[Path, GdkPixbuf.Pixbuf]] = []
        self._work = _ConverterWork()
        self._trouble: Optional[str] = None
        self._job_counter: int = 0
        self._shots_seq: int = 0
        self._choosing: bool = False
        self._shot_timer: Optional[int] = None
        self._picker_win: Optional[_AreaPickerWindow] = None
        self._stopped: bool = False

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._css_provider = Gtk.CssProvider()
        self._css
