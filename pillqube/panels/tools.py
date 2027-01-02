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


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _clear_children(container: Gtk.Container) -> None:
    for child in container.get_children():
        container.remove(child)
        child.destroy()


def _norm_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm.startswith("//") and not norm.startswith("///"):
        return norm[1:]
    return norm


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
    """Return ``(kind, unique_valid_files)`` when all dropped files share one convertible kind."""
    valid: list[str] = []
    seen: set[str] = set()
    chosen_kind: Optional[Kind] = None
    for raw in files:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            continue
        if not os.path.isfile(raw):
            continue
        norm = _norm_path(raw)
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
    src_norm = _norm_path(os.path.abspath(src))
    candidate = src.with_name(f"{src.stem}.{ext}")
    if (
        not os.path.lexists(candidate)
        and _norm_path(os.path.abspath(candidate)) != src_norm
    ):
        return candidate
    for idx in range(2, 10_000):
        numbered = src.with_name(f"{src.stem} ({idx}).{ext}")
        if not os.path.lexists(numbered):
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


def _kill_proc_group(proc: subprocess.Popen[Any]) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _run_cancellable_proc(
    cmd: list[str],
    stop_event: Optional[threading.Event] = None,
    timeout_s: float = CMD_TIMEOUT_S,
) -> int:
    """Run ``cmd`` in its own process group with prompt cancel and timeout cleanup."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_cmd_env(),
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_s
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        if stop_event is not None and stop_event.is_set():
            _kill_proc_group(proc)
            raise InterruptedError("cancelled")
        if time.monotonic() >= deadline:
            _kill_proc_group(proc)
            raise TimeoutError("conversion timed out")
        if stop_event is not None:
            stop_event.wait(0.1)
        else:
            time.sleep(0.1)


# --- Tool availability probes ---


def _find_libreoffice() -> Optional[str]:
    return shutil.which("libreoffice") or shutil.which("soffice")


def _find_ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def _find_ffprobe() -> Optional[str]:
    return shutil.which("ffprobe")


def _find_pdftoppm() -> Optional[str]:
    return shutil.which("pdftoppm")


def _has_pillow() -> bool:
    try:
        return importlib.util.find_spec("PIL") is not None
    except (ImportError, ValueError):
        return False


def _probe_tools() -> tuple[Optional[str], Optional[str], Optional[str], bool]:
    return (_find_libreoffice(), _find_ffmpeg(), _find_pdftoppm(), _has_pillow())


def available_offers(
    kind: Kind,
    files: list[str],
    *,
    tools: Optional[tuple[Optional[str], Optional[str], Optional[str], bool]] = None,
) -> list[To]:
    lo, ff, ppm, has_pil = tools if tools is not None else _probe_tools()
    has_lo = lo is not None
    has_ff = ff is not None
    has_ppm = ppm is not None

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


def _orient_pixbuf(pixbuf: GdkPixbuf.Pixbuf) -> GdkPixbuf.Pixbuf:
    oriented = pixbuf.apply_embedded_orientation()
    return oriented if oriented is not None else pixbuf


def _flatten_pixbuf_rgb(pixbuf: GdkPixbuf.Pixbuf) -> GdkPixbuf.Pixbuf:
    if not pixbuf.get_has_alpha():
        return pixbuf
    w, h = pixbuf.get_width(), pixbuf.get_height()
    bg = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    if bg is None:
        return pixbuf
    bg.fill(0xFFFFFFFF)
    pixbuf.composite(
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


def _pil_orient_rgb(img: Any, *, allow_alpha: bool) -> Any:
    from PIL import Image, ImageOps

    try:
        transposed = ImageOps.exif_transpose(img)
    except Exception:  # noqa: BLE001
        transposed = img

    if allow_alpha:
        return transposed

    has_alpha = transposed.mode in ("RGBA", "LA", "PA") or (
        transposed.mode == "P" and "transparency" in transposed.info
    )
    if has_alpha:
        rgba = transposed.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return transposed.convert("RGB") if transposed.mode != "RGB" else transposed.copy()


def _convert_picture_single(
    src: Path,
    target: To,
    stop_event: Optional[threading.Event] = None,
) -> Path:
    abs_src = os.path.abspath(src)
    dest = _unique_out_path(src, target.ext)

    if target is To.PDF:
        return _convert_pictures_to_pdf([src], dest)

    try:
        if target is To.WEBP:
            if _has_pillow():
                from PIL import Image

                with Image.open(abs_src) as img:
                    oriented = _pil_orient_rgb(img, allow_alpha=True)
                    oriented.save(dest, format="WEBP", quality=90)
                return dest
            ffmpeg = _find_ffmpeg()
            if ffmpeg is None:
                raise RuntimeError("WebP needs Pillow or ffmpeg")
            rc = _run_cancellable_proc(
                [
                    ffmpeg,
                    "-nostdin",
                    "-y",
                    "-nostats",
                    "-loglevel",
                    "error",
                    "-i",
                    abs_src,
                    "-q:v",
                    "90",
                    os.path.abspath(dest),
                ],
                stop_event,
            )
            if rc != 0 or not dest.exists():
                raise RuntimeError("ffmpeg could not write WebP")
            return dest

        if _has_pillow():
            from PIL import Image

            with Image.open(abs_src) as img:
                if target is To.JPG:
                    _pil_orient_rgb(img, allow_alpha=False).save(
                        dest, format="JPEG", quality=92
                    )
                elif target is To.PNG:
                    _pil_orient_rgb(img, allow_alpha=True).save(dest, format="PNG")
                elif target is To.BMP:
                    _pil_orient_rgb(img, allow_alpha=False).save(dest, format="BMP")
                else:
                    raise RuntimeError(f"Unsupported format: {target.label}")
            return dest

        pixbuf = GdkPixbuf.Pixbuf.new_from_file(abs_src)
        if pixbuf is None:
            raise RuntimeError("Could not read image")
        pixbuf = _orient_pixbuf(pixbuf)
        if target is To.JPG:
            _flatten_pixbuf_rgb(pixbuf).savev(str(dest), "jpeg", ["quality"], ["92"])
        elif target is To.PNG:
            pixbuf.savev(str(dest), "png", [], [])
        elif target is To.BMP:
            _flatten_pixbuf_rgb(pixbuf).savev(str(dest), "bmp", [], [])
        else:
            raise RuntimeError(f"Unsupported format: {target.label}")
        return dest
    except Exception:
        dest.unlink(missing_ok=True)
        raise


def _convert_pictures_to_pdf(sources: list[Path], dest: Path) -> Path:
    try:
        if _has_pillow():
            from PIL import Image

            pages: list[Any] = []
            try:
                for src in sources:
                    with Image.open(os.path.abspath(src)) as img:
                        pages.append(_pil_orient_rgb(img, allow_alpha=False))
                if not pages:
                    raise RuntimeError("No readable images")
                pages[0].save(
                    dest,
                    format="PDF",
                    save_all=True,
                    append_images=pages[1:],
                )
                return dest
            finally:
                for page in pages:
                    try:
                        page.close()
                    except Exception:  # noqa: BLE001
                        pass

        pixbufs: list[GdkPixbuf.Pixbuf] = []
        for src in sources:
            pb = GdkPixbuf.Pixbuf.new_from_file(os.path.abspath(src))
            if pb is not None:
                pixbufs.append(_orient_pixbuf(pb))
        if not pixbufs:
            raise RuntimeError("No readable images")

        surface = cairo.PDFSurface(
            str(dest),
            pixbufs[0].get_width() * 0.75,
            pixbufs[0].get_height() * 0.75,
        )
        cr = cairo.Context(surface)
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
                os.path.abspath(src),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            env=_cmd_env(),
            check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and raw:
            val = float(raw)
            return val if math.isfinite(val) and val > 0.0 else 0.0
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

    abs_src = os.path.abspath(src)
    dest = _unique_out_path(src, target.ext)
    abs_dest = os.path.abspath(dest)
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
        ],
        To.GIF: [
            "-vf",
            "fps=12,scale=min(640\\,iw):-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
        ],
    }
    args = codec_args.get(target)
    if args is None:
        raise RuntimeError(f"Unsupported format: {target.label}")

    cmd = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-nostats",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-i",
        abs_src,
        *args,
        abs_dest,
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        env=_cmd_env(),
        start_new_session=True,
    )
    deadline = time.monotonic() + CMD_TIMEOUT_S
    buf = b""
    eof = False
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            if stop_event.is_set():
                _kill_proc_group(proc)
                dest.unlink(missing_ok=True)
                raise InterruptedError("cancelled")
            if time.monotonic() >= deadline:
                _kill_proc_group(proc)
                dest.unlink(missing_ok=True)
                raise TimeoutError("ffmpeg timed out")

            if not eof:
                try:
                    ready, _w, _x = select.select([fd], [], [], 0.2)
                except (OSError, ValueError):
                    ready = []
                if ready:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        eof = True
                    else:
                        buf += chunk
                        while b"\n" in buf:
                            raw_line, buf = buf.split(b"\n", 1)
                            if duration_s > 0.0 and raw_line.startswith(b"out_time_us="):
                                raw_us = raw_line.split(b"=", 1)[1].strip().decode("ascii", "ignore")
                                if _ASCII_DIGITS_RE.fullmatch(raw_us):
                                    cur_s = int(raw_us) / 1_000_000.0
                                    on_file_progress(min(0.99, cur_s / duration_s))
            elif proc.poll() is not None:
                break
            else:
                time.sleep(0.05)

        ret = proc.wait(timeout=2.0)
    except InterruptedError:
        raise
    except Exception:
        _kill_proc_group(proc)
        dest.unlink(missing_ok=True)
        raise
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    if ret != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg couldn't convert this file")
    on_file_progress(1.0)
    return dest


def _convert_document_libreoffice(
    src: Path,
    kind: Kind,
    target: To,
    stop_event: Optional[threading.Event] = None,
) -> Path:
    lo = _find_libreoffice()
    if lo is None:
        raise RuntimeError("Needs LibreOffice (free)")

    abs_src = os.path.abspath(src)
    with tempfile.TemporaryDirectory(prefix="pillqube-lo-") as tmp_str:
        tmp_dir = Path(tmp_str)
        profile_uri = (tmp_dir / "profile").as_uri()
        cmd = [
            lo,
            "--headless",
            f"-env:UserInstallation={profile_uri}",
        ]
        if kind is Kind.PDF:
            cmd.append("--infilter=writer_pdf_import")
        cmd.extend(["--convert-to", target.ext, "--outdir", str(tmp_dir), abs_src])

        rc = _run_cancellable_proc(cmd, stop_event, timeout_s=CMD_TIMEOUT_S)
        if rc != 0:
            raise RuntimeError("LibreOffice couldn't convert this file")

        expected = tmp_dir / f"{src.stem}.{target.ext}"
        if expected.is_file():
            produced = expected
        else:
            matches = [
                p
                for p in tmp_dir.iterdir()
                if p.is_file() and p.suffix.lower() == f".{target.ext}"
            ]
            if not matches:
                raise RuntimeError("LibreOffice produced no output file")
            produced = matches[0]

        dest = _unique_out_path(src, target.ext)
        shutil.move(str(produced), str(dest))
        return dest


def _convert_pdf_to_png(
    src: Path,
    stop_event: Optional[threading.Event] = None,
) -> list[Path]:
    ppm = _find_pdftoppm()
    if ppm is None:
        raise RuntimeError("Needs pdftoppm (poppler-utils)")

    abs_src = os.path.abspath(src)
    with tempfile.TemporaryDirectory(prefix="pillqube-pdf-") as tmp_str:
        tmp_dir = Path(tmp_str)
        prefix = tmp_dir / "page"
        rc = _run_cancellable_proc(
            [ppm, "-png", "-r", "150", "--", abs_src, str(prefix)],
            stop_event,
            timeout_s=CMD_TIMEOUT_S,
        )
        if rc != 0:
            raise RuntimeError("Could not render PDF pages")

        pages = sorted(tmp_dir.glob("page-*.png"))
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


# --- Screenshot capture & thumbnails ---


def _write_screenshot_png(pixbuf: GdkPixbuf.Pixbuf) -> Path:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    base = SCREENSHOTS_DIR / f"Screenshot {stamp}.png"
    target = _unique_out_path(base, "png") if os.path.lexists(base) else base
    pixbuf.savev(str(target), "png", [], [])
    return target


def _save_screenshot_pixbuf(pixbuf: GdkPixbuf.Pixbuf, copy_to_clip: bool) -> Path:
    target = _write_screenshot_png(pixbuf)
    if copy_to_clip:
        try:
            clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            if clip is not None:
                clip.set_image(pixbuf)
                clip.store()
        except Exception as exc:  # noqa: BLE001
            logger.debug("screenshot clipboard copy failed: %s", exc)
    return target


def _grab_root_pixbuf() -> Optional[GdkPixbuf.Pixbuf]:
    root = Gdk.get_default_root_window()
    if root is None:
        return None
    w, h = root.get_width(), root.get_height()
    if w <= 0 or h <= 0:
        return None
    return Gdk.pixbuf_get_from_window(root, 0, 0, w, h)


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
        return Gdk.pixbuf_get_from_window(root, 0, 0, rw, rh)
    geo = mon.get_geometry()
    x = max(0, min(rw - 1, geo.x))
    y = max(0, min(rh - 1, geo.y))
    w = max(1, min(rw - x, geo.width))
    h = max(1, min(rh - y, geo.height))
    return Gdk.pixbuf_get_from_window(root, x, y, w, h)


def _list_recent_screenshots(limit: int = SHOWN_SHOTS) -> list[tuple[Path, bytes]]:
    if not SCREENSHOTS_DIR.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    try:
        for entry in SCREENSHOTS_DIR.iterdir():
            if entry.suffix.lower() not in _SHOT_EXTS:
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
    out: list[tuple[Path, bytes]] = []
    for _mtime, path in candidates[:limit]:
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_THUMB_SOURCE_BYTES + 1)
            if raw and len(raw) <= MAX_THUMB_SOURCE_BYTES:
                out.append((path, raw))
        except OSError:
            continue
    return out


def _decode_thumb(
    raw_bytes: bytes, target_px: int = THUMB_MAX_PX
) -> Optional[GdkPixbuf.Pixbuf]:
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
        return _orient_pixbuf(pb) if pb is not None else None
    except GLib.Error:
        return None
    finally:
        if not closed:
            try:
                loader.close()
            except GLib.Error:
                pass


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
        self._banner_center_x: Optional[float] = None

        display = Gdk.Display.get_default()
        root = Gdk.get_default_root_window()
        win_w = root.get_width() if root is not None else snapshot.get_width()
        win_h = root.get_height() if root is not None else snapshot.get_height()
        n_monitors = display.get_n_monitors() if display is not None else 1

        if display is not None:
            seat = display.get_default_seat()
            mon = None
            if seat is not None and seat.get_pointer() is not None:
                _scr, px, py = seat.get_pointer().get_position()
                mon = display.get_monitor_at_point(int(px), int(py))
            if mon is None:
                mon = display.get_primary_monitor()
            if mon is not None:
                geo = mon.get_geometry()
                self._banner_center_x = float(geo.x) + float(geo.width) / 2.0

        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.stick()
        self.set_app_paintable(True)
        if n_monitors <= 1:
            self.fullscreen()
        else:
            self.move(0, 0)
            self.set_default_size(win_w, win_h)
            self.resize(win_w, win_h)

        self._canvas = Gtk.DrawingArea()
        self._canvas.set_size_request(win_w, win_h)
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
        self.connect("delete-event", self._on_delete)
        self.add(self._canvas)
        self.show_all()
        self._canvas.grab_focus()
        self.present_with_time(Gdk.CURRENT_TIME)

    def _on_realize(self, _widget: Gtk.Widget) -> None:
        gdk_win = self.get_window()
        display = self.get_display()
        if gdk_win is not None and display is not None:
            cursor = Gdk.Cursor.new_from_name(display, "crosshair")
            if cursor is not None:
                gdk_win.set_cursor(cursor)

    def _on_delete(self, _widget: Gtk.Widget, _event: Any) -> bool:
        self._finish(None)
        return True

    def _widget_selection_rect(self) -> tuple[float, float, float, float]:
        aw = float(max(1, self._canvas.get_allocated_width()))
        ah = float(max(1, self._canvas.get_allocated_height()))
        x0 = max(0.0, min(aw, min(self._start[0], self._cur[0])))
        y0 = max(0.0, min(ah, min(self._start[1], self._cur[1])))
        x1 = max(0.0, min(aw, max(self._start[0], self._cur[0])))
        y1 = max(0.0, min(ah, max(self._start[1], self._cur[1])))
        return (x0, y0, x1 - x0, y1 - y0)

    def _pixbuf_selection_rect(self) -> tuple[int, int, int, int]:
        aw = float(max(1, self._canvas.get_allocated_width()))
        ah = float(max(1, self._canvas.get_allocated_height()))
        pw = self._snapshot.get_width()
        ph = self._snapshot.get_height()
        sx = pw / aw
        sy = ph / ah
        wx, wy, ww, wh = self._widget_selection_rect()
        x0 = max(0, min(pw, int(round(wx * sx))))
        y0 = max(0, min(ph, int(round(wy * sy))))
        x1 = max(0, min(pw, int(round((wx + ww) * sx))))
        y1 = max(0, min(ph, int(round((wy + wh) * sy))))
        return (x0, y0, x1 - x0, y1 - y0)

    def _finish(self, result: Optional[GdkPixbuf.Pixbuf]) -> None:
        if self._finished:
            return
        self._finished = True
        self.destroy()
        self._on_done(result)

    def cancel(self) -> None:
        self._finish(None)

    def _paint_snapshot(self, cr: cairo.Context, aw: float, ah: float) -> None:
        pw = float(max(1, self._snapshot.get_width()))
        ph = float(max(1, self._snapshot.get_height()))
        cr.save()
        if abs(aw - pw) > 0.5 or abs(ah - ph) > 0.5:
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
            wx, wy, ww, wh = self._widget_selection_rect()
            _px, _py, pw_sel, ph_sel = self._pixbuf_selection_rect()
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

                label = f"{pw_sel} × {ph_sel}"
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
            center_x = self._banner_center_x if self._banner_center_x is not None else aw / 2.0
            bx = max(12.0, min(aw - bw - 12.0, center_x - bw / 2.0))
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
        x, y, w, h = self._pixbuf_selection_rect()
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
        self._tools_cache: tuple[Optional[str], Optional[str], Optional[str], bool] = _probe_tools()
        self._trouble: Optional[str] = None
        self._job_counter: int = 0
        self._shots_seq: int = 0
        self._choosing: bool = False
        self._drop_hover: bool = False
        self._shot_timer: Optional[int] = None
        self._picker_win: Optional[_AreaPickerWindow] = None
        self._stopped: bool = False

        self._theme_sig: Optional[tuple[Rgba, Rgba, Rgba, Rgba]] = None
        self._css_provider = Gtk.CssProvider()
        self._css_attached: bool = False

    def _theme(self) -> config_mod.Theme:
        cfg = getattr(self.app, "config", None)
        return cfg.active_theme() if cfg is not None else config_mod.Theme()

    def _shot_copy_enabled(self) -> bool:
        cfg = getattr(self.app, "config", None)
        return bool(cfg.screenshots.copy) if cfg is not None else True

    def _shot_hotkey_text(self) -> str:
        cfg = getattr(self.app, "config", None)
        if cfg is None:
            return ""
        return format_hotkey(cfg.screenshots.key)

    def _push_note(self, title: str, detail: str, icon_name: str) -> None:
        push = getattr(self.app, "push_popup", None)
        if callable(push):
            push(PopupKind.note(title, detail, icon_name=icon_name))

    # --- Theme & CSS ---

    def _apply_css(self) -> None:
        theme = self._theme()
        sig = (theme.tint, theme.text, theme.subtext, theme.accent)
        if sig == self._theme_sig:
            return
        self._theme_sig = sig

        card_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x12)
        card_drop_bg = Rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0x22)
        btn_bg = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x1C)
        btn_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x2A)
        icon_hover = Rgba(theme.text.r, theme.text.g, theme.text.b, 0x18)

        css = f"""
        .pq-tool-card {{
            background-color: {card_bg.to_css()};
            border: 1.5px solid transparent;
            border-radius: 16px;
            padding: 11px 13px;
        }}
        .pq-tool-card-drop {{
            background-color: {card_drop_bg.to_css()};
            border: 1.5px solid {theme.accent.to_css()};
        }}
        .pq-tool-head {{
            color: {theme.text.to_css()};
            font-size: 12.5px;
            font-weight: 600;
        }}
        .pq-tool-key {{
            color: {theme.subtext.to_css()};
            font-size: 10.5px;
        }}
        .pq-tool-name {{
            color: {theme.text.to_css()};
            font-size: 13px;
            font-weight: 600;
        }}
        .pq-tool-sub {{
            color: {theme.subtext.to_css()};
            font-size: 11.5px;
        }}
        .pq-tool-btn {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 16px;
            padding: 4px 12px;
            font-size: 12px;
            font-weight: 600;
            min-height: 30px;
        }}
        .pq-tool-btn:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-tool-chip {{
            background-image: none;
            background-color: {btn_bg.to_css()};
            color: {theme.text.to_css()};
            border: none;
            border-radius: 14px;
            padding: 3px 13px;
            font-size: 12px;
            font-weight: 600;
            min-height: 26px;
        }}
        .pq-tool-chip:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-tool-corner {{
            background-image: none;
            background-color: transparent;
            color: {theme.subtext.to_css()};
            border: none;
            border-radius: 8px;
            min-width: 24px;
            min-height: 24px;
            padding: 0;
        }}
        .pq-tool-corner:hover {{
            background-color: {icon_hover.to_css()};
            color: {theme.text.to_css()};
        }}
        .pq-tool-shot {{
            background-color: {card_bg.to_css()};
            border-radius: 8px;
            padding: 3px;
        }}
        .pq-tool-shot:hover {{
            background-color: {btn_hover.to_css()};
        }}
        .pq-tool-progress trough {{
            background-color: {icon_hover.to_css()};
            border-radius: 3px;
            min-height: 6px;
        }}
        .pq-tool-progress progress {{
            background-color: {theme.accent.to_css()};
            border-radius: 3px;
            min-height: 6px;
        }}
        .pq-tool-flow child {{
            padding: 0;
            background: transparent;
            border: none;
        }}
        """
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
        except GLib.Error as exc:
            logger.debug("tools CSS update failed: %s", exc)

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

        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        # Left card: Screenshots
        shot_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        shot_card.get_style_context().add_class("pq-tool-card")
        shot_card.set_size_request(SHOT_CARD_W_PX, -1)
        shot_card.set_hexpand(False)

        shot_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        shot_title = Gtk.Label(label="Screenshot")
        shot_title.get_style_context().add_class("pq-tool-head")
        shot_title.set_xalign(0.0)
        self._shot_key_lbl = Gtk.Label()
        self._shot_key_lbl.get_style_context().add_class("pq-tool-key")
        self._shot_key_lbl.set_xalign(1.0)
        folder_btn = Gtk.Button()
        folder_btn.set_relief(Gtk.ReliefStyle.NONE)
        folder_btn.set_focus_on_click(False)
        folder_btn.get_style_context().add_class("pq-tool-corner")
        folder_btn.set_tooltip_text("Open screenshots folder")
        folder_icon = Gtk.Image.new_from_icon_name("folder-open-symbolic", Gtk.IconSize.MENU)
        folder_icon.set_pixel_size(13)
        folder_btn.set_image(folder_icon)
        folder_btn.connect("clicked", self._on_open_shots_folder)
        shot_head.pack_start(shot_title, False, False, 0)
        shot_head.pack_start(self._shot_key_lbl, True, True, 0)
        shot_head.pack_end(folder_btn, False, False, 0)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_homogeneous(True)
        area_btn = self._make_icon_btn("select-rectangular-symbolic", "Area", self._on_shot_area)
        screen_btn = self._make_icon_btn("video-display-symbolic", "Screen", self._on_shot_screen)
        btn_row.pack_start(area_btn, True, True, 0)
        btn_row.pack_start(screen_btn, True, True, 0)

        self._shots_stack = Gtk.Stack()
        self._shots_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._shots_stack.set_vexpand(True)

        shots_empty = Gtk.Label(label="The last ones show here")
        shots_empty.get_style_context().add_class("pq-tool-sub")
        shots_empty.set_halign(Gtk.Align.CENTER)
        shots_empty.set_valign(Gtk.Align.CENTER)
        self._shots_stack.add_named(shots_empty, "empty")

        self._shots_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._shots_row.set_homogeneous(True)
        self._shots_row.set_vexpand(True)
        self._shots_stack.add_named(self._shots_row, "list")

        shot_card.pack_start(shot_head, False, False, 0)
        shot_card.pack_start(btn_row, False, False, 0)
        shot_card.pack_start(self._shots_stack, True, True, 0)

        # Right card: File converter (accepts direct URI drops with visual highlight)
        conv_drop = Gtk.EventBox()
        conv_drop.set_visible_window(False)
        conv_drop.set_hexpand(True)
        conv_drop.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        conv_drop.drag_dest_add_uri_targets()
        conv_drop.connect("drag-motion", self._on_convert_drag_motion)
        conv_drop.connect("drag-leave", self._on_convert_drag_leave)
        conv_drop.connect("drag-data-received", self._on_convert_drop)

        self._conv_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._conv_card.get_style_context().add_class("pq-tool-card")
        self._conv_card.set_hexpand(True)

        self._conv_stack = Gtk.Stack()
        self._conv_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._conv_stack.set_vexpand(True)

        # State 1: Empty
        empty_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        empty_head = Gtk.Label(label="Convert files")
        empty_head.get_style_context().add_class("pq-tool-head")
        empty_head.set_xalign(0.0)
        empty_icon = Gtk.Image.new_from_icon_name(
            "document-save-symbolic", Gtk.IconSize.LARGE_TOOLBAR
        )
        empty_icon.set_pixel_size(22)
        empty_icon.set_margin_top(6)
        self._empty_hint_lbl = Gtk.Label(label="Drop pictures, videos or documents here")
        self._empty_hint_lbl.get_style_context().add_class("pq-tool-sub")
        self._empty_hint_lbl.set_line_wrap(True)
        self._empty_hint_lbl.set_justify(Gtk.Justification.CENTER)
        choose_btn = Gtk.Button(label="Choose files")
        choose_btn.set_relief(Gtk.ReliefStyle.NONE)
        choose_btn.set_focus_on_click(False)
        choose_btn.set_halign(Gtk.Align.CENTER)
        choose_btn.get_style_context().add_class("pq-tool-btn")
        choose_btn.connect("clicked", self._on_choose_files)
        empty_page.pack_start(empty_head, False, False, 0)
        empty_page.pack_start(empty_icon, False, False, 0)
        empty_page.pack_start(self._empty_hint_lbl, False, False, 0)
        empty_page.pack_end(choose_btn, False, False, 0)
        self._conv_stack.add_named(empty_page, "empty")

        # State 2: Ready
        ready_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ready_head = self._build_conv_header(on_clear=self._on_clear_work)
        self._ready_name_lbl = Gtk.Label()
        self._ready_name_lbl.get_style_context().add_class("pq-tool-name")
        self._ready_name_lbl.set_xalign(0.0)
        self._ready_name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._ready_hint_lbl = Gtk.Label()
        self._ready_hint_lbl.get_style_context().add_class("pq-tool-sub")
        self._ready_hint_lbl.set_xalign(0.0)
        self._ready_hint_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._formats_box = Gtk.FlowBox()
        self._formats_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._formats_box.set_column_spacing(6)
        self._formats_box.set_row_spacing(6)
        self._formats_box.set_max_children_per_line(6)
        self._formats_box.set_valign(Gtk.Align.START)
        self._formats_box.get_style_context().add_class("pq-tool-flow")
        ready_page.pack_start(ready_head, False, False, 0)
        ready_page.pack_start(self._ready_name_lbl, False, False, 0)
        ready_page.pack_start(self._ready_hint_lbl, False, False, 0)
        ready_page.pack_start(self._formats_box, True, True, 2)
        self._conv_stack.add_named(ready_page, "ready")

        # State 3: Running
        run_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        run_head = Gtk.Label(label="Convert files")
        run_head.get_style_context().add_class("pq-tool-head")
        run_head.set_xalign(0.0)
        self._run_name_lbl = Gtk.Label()
        self._run_name_lbl.get_style_context().add_class("pq-tool-name")
        self._run_name_lbl.set_xalign(0.0)
        self._run_name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._run_status_lbl = Gtk.Label()
        self._run_status_lbl.get_style_context().add_class("pq-tool-sub")
        self._run_status_lbl.set_xalign(0.0)
        self._run_bar = Gtk.ProgressBar()
        self._run_bar.get_style_context().add_class("pq-tool-progress")
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.set_relief(Gtk.ReliefStyle.NONE)
        cancel_btn.set_focus_on_click(False)
        cancel_btn.set_halign(Gtk.Align.START)
        cancel_btn.get_style_context().add_class("pq-tool-btn")
        cancel_btn.connect("clicked", self._on_cancel_job)
        run_page.pack_start(run_head, False, False, 0)
        run_page.pack_start(self._run_name_lbl, False, False, 0)
        run_page.pack_start(self._run_status_lbl, False, False, 0)
        run_page.pack_start(self._run_bar, False, False, 4)
        run_page.pack_end(cancel_btn, False, False, 0)
        self._conv_stack.add_named(run_page, "running")

        # State 4: Done
        done_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        done_head = self._build_conv_header(on_clear=self._on_clear_work)
        self._done_name_lbl = Gtk.Label()
        self._done_name_lbl.get_style_context().add_class("pq-tool-name")
        self._done_name_lbl.set_xalign(0.0)
        self._done_name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._done_sub_lbl = Gtk.Label()
        self._done_sub_lbl.get_style_context().add_class("pq-tool-sub")
        self._done_sub_lbl.set_xalign(0.0)
        self._done_sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        done_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        done_btns.set_homogeneous(True)
        show_btn = self._make_icon_btn("folder-open-symbolic", "Show it", self._on_show_made)
        more_btn = Gtk.Button(label="More files")
        more_btn.set_relief(Gtk.ReliefStyle.NONE)
        more_btn.set_focus_on_click(False)
        more_btn.get_style_context().add_class("pq-tool-btn")
        more_btn.connect("clicked", self._on_choose_files)
        done_btns.pack_start(show_btn, True, True, 0)
        done_btns.pack_start(more_btn, True, True, 0)
        done_page.pack_start(done_head, False, False, 0)
        done_page.pack_start(self._done_name_lbl, False, False, 0)
        done_page.pack_start(self._done_sub_lbl, False, False, 0)
        done_page.pack_end(done_btns, False, False, 0)
        self._conv_stack.add_named(done_page, "done")

        self._conv_card.pack_start(self._conv_stack, True, True, 0)
        conv_drop.add(self._conv_card)

        root.pack_start(shot_card, False, False, 0)
        root.pack_start(conv_drop, True, True, 0)

        self._apply_css()
        root.show_all()
        self._refresh_shots_ui()
        self._refresh_converter_ui()
        return root

    def _build_conv_header(self, on_clear: Callable[[Gtk.Button], None]) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        lbl = Gtk.Label(label="Convert files")
        lbl.get_style_context().add_class("pq-tool-head")
        lbl.set_xalign(0.0)
        close_btn = Gtk.Button()
        close_btn.set_relief(Gtk.ReliefStyle.NONE)
        close_btn.set_focus_on_click(False)
        close_btn.get_style_context().add_class("pq-tool-corner")
        close_btn.set_tooltip_text("Clear")
        close_icon = Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        close_icon.set_pixel_size(12)
        close_btn.set_image(close_icon)
        close_btn.connect("clicked", on_clear)
        row.pack_start(lbl, True, True, 0)
        row.pack_end(close_btn, False, False, 0)
        return row

    def _make_icon_btn(
        self,
        icon_name: str,
        label: str,
        callback: Callable[[Gtk.Button], None],
    ) -> Gtk.Button:
        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_focus_on_click(False)
        btn.get_style_context().add_class("pq-tool-btn")
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        inner.set_halign(Gtk.Align.CENTER)
        img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
        img.set_pixel_size(13)
        inner.pack_start(img, False, False, 0)
        inner.pack_start(Gtk.Label(label=label), False, False, 0)
        btn.add(inner)
        btn.connect("clicked", callback)
        return btn

    # --- Panel lifecycle ---

    def on_open(self) -> None:
        super().on_open()
        self._tools_cache = _probe_tools()
        self._theme_sig = None
        self._apply_css()
        self._refresh_shots_async()
        self._refresh_converter_ui()
        if self._widget is not None:
            self._shot_key_lbl.set_text(self._shot_hotkey_text())

    def on_close(self) -> None:
        super().on_close()
        self._trouble = None
        self._set_drop_hover(False)

    def on_rest(self) -> None:
        if not self._is_open:
            self._shots.clear()

    def on_event(self, event_name: str, payload: Any = None) -> None:
        if event_name == "config_changed":
            self._theme_sig = None
            self._apply_css()
            if self._widget is not None:
                self._shot_key_lbl.set_text(self._shot_hotkey_text())
        elif event_name == "tool_files" and isinstance(payload, list):
            self._tools_cache = _probe_tools()
            self._take_files([str(p) for p in payload])
        elif event_name == "take_screenshot":
            whole = bool(payload) if isinstance(payload, bool) else False
            self.schedule_screenshot(whole=whole)

    def holds_open(self) -> bool:
        return self._choosing or self._picker_win is not None

    def shutdown(self) -> None:
        self._stopped = True
        if self._shot_timer is not None:
            GLib.source_remove(self._shot_timer)
            self._shot_timer = None
        if self._picker_win is not None:
            self._picker_win.cancel()
            self._picker_win = None
        if self._work.stop_event is not None:
            self._work.stop_event.set()
        self._shots.clear()
        if self._css_attached:
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.remove_provider_for_screen(screen, self._css_provider)
            self._css_attached = False
        super().shutdown()

    # --- Screenshots ---

    def schedule_screenshot(self, *, whole: bool) -> None:
        if self._picker_win is not None:
            self._picker_win.cancel()
            self._picker_win = None
            return
        if hasattr(self.app, "collapse"):
            self.app.collapse()
        if self._shot_timer is not None:
            GLib.source_remove(self._shot_timer)
        self._shot_timer = GLib.timeout_add(
            SHOT_WAIT_MS,
            lambda w=whole: self._perform_screenshot(w),
        )

    def _perform_screenshot(self, whole: bool) -> bool:
        self._shot_timer = None
        if self._stopped:
            return False

        if whole:
            pixbuf = _grab_current_monitor_pixbuf()
            if pixbuf is None:
                self._push_note(
                    "No screenshot",
                    "The desktop didn't allow capture just now",
                    "dialog-warning-symbolic",
                )
                return False
            self._finalize_screenshot(pixbuf)
            return False

        snapshot = _grab_root_pixbuf()
        if snapshot is None:
            self._push_note(
                "No screenshot",
                "The desktop didn't allow capture just now",
                "dialog-warning-symbolic",
            )
            return False

        def _on_picked(cropped: Optional[GdkPixbuf.Pixbuf]) -> None:
            self._picker_win = None
            if cropped is not None:
                self._finalize_screenshot(cropped)

        self._picker_win = _AreaPickerWindow(
            snapshot=snapshot,
            accent=self._theme().accent,
            on_done=_on_picked,
        )
        return False

    def _finalize_screenshot(self, pixbuf: GdkPixbuf.Pixbuf) -> None:
        copy_flag = self._shot_copy_enabled()
        if copy_flag:
            try:
                clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                if clip is not None:
                    clip.set_image(pixbuf)
                    clip.store()
            except Exception as exc:  # noqa: BLE001
                logger.debug("screenshot clipboard copy failed: %s", exc)

        def _done(_result: Any, err: Optional[Exception]) -> None:
            if self._stopped:
                return
            if err is not None:
                logger.debug("saving screenshot failed: %s", err)
                self._push_note(
                    "No screenshot",
                    "It couldn't be saved",
                    "dialog-warning-symbolic",
                )
                return
            detail = (
                "Copied, and kept in the Tools tab"
                if copy_flag
                else "Kept in the Tools tab"
            )
            self._push_note("Screenshot taken", detail, "camera-photo-symbolic")
            self._refresh_shots_async()

        run_background(lambda pb=pixbuf: _write_screenshot_png(pb), _done)

    def _refresh_shots_async(self) -> None:
        if self._stopped:
            return
        self._shots_seq += 1
        seq = self._shots_seq

        def _work() -> list[tuple[Path, GdkPixbuf.Pixbuf]]:
            decoded: list[tuple[Path, GdkPixbuf.Pixbuf]] = []
            for path, raw_bytes in _list_recent_screenshots():
                thumb = _decode_thumb(raw_bytes, THUMB_MAX_PX)
                if thumb is not None:
                    decoded.append((path, thumb))
            return decoded

        def _done(result: Any, err: Optional[Exception]) -> None:
            if self._stopped or err is not None or seq != self._shots_seq:
                return
            self._shots = list(result)
            self._refresh_shots_ui()

        run_background(_work, _done)

    def _refresh_shots_ui(self) -> None:
        if self._widget is None:
            return
        self._shot_key_lbl.set_text(self._shot_hotkey_text())
        _clear_children(self._shots_row)

        if not self._shots:
            self._shots_stack.set_visible_child_name("empty")
            return

        for path, thumb in self._shots:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_focus_on_click(False)
            btn.get_style_context().add_class("pq-tool-shot")
            btn.set_tooltip_text(path.name)
            area = Gtk.DrawingArea()
            area.set_hexpand(True)
            area.set_vexpand(True)
            area.connect("draw", self._draw_shot_thumb, thumb)
            btn.add(area)
            btn.connect("clicked", self._on_open_shot, path)
            self._shots_row.pack_start(btn, True, True, 0)

        self._shots_row.show_all()
        self._shots_stack.set_visible_child_name("list")

    def _draw_shot_thumb(
        self,
        widget: Gtk.DrawingArea,
        cr: cairo.Context,
        pixbuf: GdkPixbuf.Pixbuf,
    ) -> bool:
        aw = float(widget.get_allocated_width())
        ah = float(widget.get_allocated_height())
        pw = float(pixbuf.get_width())
        ph = float(pixbuf.get_height())
        if aw <= 1.0 or ah <= 1.0 or pw <= 0.0 or ph <= 0.0:
            return False

        scale = min(aw / pw, ah / ph)
        dw = pw * scale
        dh = ph * scale
        ox = (aw - dw) / 2.0
        oy = (ah - dh) / 2.0

        cr.save()
        _rounded_rect(cr, ox, oy, dw, dh, 5.0)
        cr.clip()
        cr.translate(ox, oy)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0.0, 0.0)
        cr.paint()
        cr.restore()
        return False

    # --- File converter ---

    def _set_drop_hover(self, active: bool) -> None:
        if active == self._drop_hover or self._widget is None:
            return
        self._drop_hover = active
        ctx = self._conv_card.get_style_context()
        if active:
            ctx.add_class("pq-tool-card-drop")
        else:
            ctx.remove_class("pq-tool-card-drop")

    def _take_files(self, files: list[str]) -> None:
        if self._work.state is _WorkState.RUNNING:
            self._trouble = "Wait for this one first"
            self._refresh_converter_ui()
            return
        grouped = together(files)
        if grouped is None:
            self._trouble = "That kind of file can't be converted"
            self._refresh_converter_ui()
            return
        kind, valid = grouped
        self._work = _ConverterWork(state=_WorkState.READY, kind=kind, files=valid)
        self._trouble = None
        self._refresh_converter_ui()

    def _start_conversion(self, target: To) -> None:
        if self._work.state is not _WorkState.READY or self._work.kind is None:
            return
        kind = self._work.kind
        files = list(self._work.files)
        self._job_counter += 1
        job_id = self._job_counter
        stop_event = threading.Event()
        self._work = _ConverterWork(
            state=_WorkState.RUNNING,
            kind=kind,
            files=files,
            job_id=job_id,
            target=target,
            part=0.0,
            stop_event=stop_event,
        )
        self._trouble = None
        self._refresh_converter_ui()

        def _report_progress(frac: float) -> None:
            if not self._stopped:
                GLib.idle_add(self._on_job_progress, job_id, max(0.0, min(1.0, frac)))

        def _worker() -> None:
            made: list[str] = []
            failed: list[str] = []
            stopped = False
            last_why = "Could not convert this file"
            paths = [Path(p) for p in files]

            if kind is Kind.PICTURE and target is To.PDF and len(paths) > 1:
                try:
                    dest = _unique_out_path(paths[0], "pdf")
                    out_file = _convert_pictures_to_pdf(paths, dest)
                    made.append(str(out_file))
                except Exception as exc:  # noqa: BLE001
                    failed.extend(files)
                    last_why = str(exc) or last_why
                _report_progress(1.0)
            else:
                total = max(1, len(paths))
                for idx, src in enumerate(paths):
                    if stop_event.is_set():
                        stopped = True
                        failed.extend(str(p) for p in paths[idx:])
                        break
                    base = idx / float(total)
                    span = 1.0 / float(total)
                    try:
                        if kind is Kind.PICTURE:
                            out_path = _convert_picture_single(src, target, stop_event)
                            made.append(str(out_path))
                        elif kind in (Kind.SOUND, Kind.VIDEO):
                            out_path = _convert_media_ffmpeg(
                                src,
                                target,
                                stop_event,
                                lambda f, b=base, s=span: _report_progress(b + f * s),
                            )
                            made.append(str(out_path))
                        elif kind is Kind.PDF and target is To.PNG:
                            outputs = _convert_pdf_to_png(src, stop_event)
                            made.extend(str(p) for p in outputs)
                        else:
                            out_path = _convert_document_libreoffice(
                                src, kind, target, stop_event
                            )
                            made.append(str(out_path))
                    except InterruptedError:
                        stopped = True
                        failed.extend(str(p) for p in paths[idx:])
                        break
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("conversion failed for %s: %s", src, exc)
                        failed.append(str(src))
                        last_why = str(exc) or last_why
                    _report_progress((idx + 1) / float(total))

            outcome = Outcome(made=made, failed=failed, stopped=stopped, why=last_why)
            if not self._stopped:
                GLib.idle_add(self._on_job_done, job_id, outcome)

        thread = threading.Thread(target=_worker, name="pillqube-convert", daemon=True)
        thread.start()

    def _on_job_progress(self, job_id: int, part: float) -> bool:
        if self._work.state is _WorkState.RUNNING and self._work.job_id == job_id:
            self._work.part = part
            if self._widget is not None and self._work.target is not None:
                self._run_status_lbl.set_text(
                    f"To {self._work.target.label}  ·  {int(part * 100)}%"
                )
                self._run_bar.set_fraction(part)
        return False

    def _on_job_done(self, job_id: int, outcome: Outcome) -> bool:
        if self._work.state is not _WorkState.RUNNING or self._work.job_id != job_id:
            return False
        kind = self._work.kind
        files = list(self._work.files)
        self._trouble = None

        if outcome.made:
            title = "Converted" if not outcome.failed else "Not all converted"
            self._push_note(title, made_text(outcome.made), "object-select-symbolic")
            self._work = _ConverterWork(state=_WorkState.DONE, outcome=outcome)
        else:
            self._work = _ConverterWork(state=_WorkState.READY, kind=kind, files=files)
            if not outcome.stopped:
                self._trouble = outcome.why
                self._push_note("Not converted", outcome.why, "dialog-warning-symbolic")

        self._refresh_converter_ui()
        return False

    def _refresh_converter_ui(self) -> None:
        if self._widget is None:
            return
        state = self._work.state
        if state is _WorkState.EMPTY:
            self._empty_hint_lbl.set_text(
                self._trouble or "Drop pictures, videos or documents here"
            )
            self._conv_stack.set_visible_child_name("empty")
            return

        if state is _WorkState.READY and self._work.kind is not None:
            kind = self._work.kind
            files = self._work.files
            self._ready_name_lbl.set_text(called(kind, files))

            lo, ff, _ppm, _has_pil = self._tools_cache
            offers = available_offers(kind, files, tools=self._tools_cache)
            missing_lo = kind.is_document and lo is None
            missing_ff = kind in (Kind.SOUND, Kind.VIDEO) and ff is None

            if self._trouble:
                hint = self._trouble
            elif kind is Kind.PDF and missing_lo:
                hint = "Into Word it needs LibreOffice (free)"
            elif missing_lo:
                hint = "Needs LibreOffice (free)"
            elif missing_ff:
                hint = "Needs ffmpeg (free)"
            elif kind is Kind.PICTURE and len(files) > 1:
                hint = "Make them… (one PDF for all)"
            else:
                hint = "Make it…"
            self._ready_hint_lbl.set_text(hint)

            _clear_children(self._formats_box)
            for target in offers:
                btn = Gtk.Button(label=target.label)
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_focus_on_click(False)
                btn.get_style_context().add_class("pq-tool-chip")
                btn.connect("clicked", self._on_pick_format, target)
                self._formats_box.add(btn)
            if missing_lo:
                lo_btn = Gtk.Button(label="Get LibreOffice")
                lo_btn.set_relief(Gtk.ReliefStyle.NONE)
                lo_btn.set_focus_on_click(False)
                lo_btn.get_style_context().add_class("pq-tool-chip")
                lo_btn.connect("clicked", self._on_get_libreoffice)
                self._formats_box.add(lo_btn)
            for child in self._formats_box.get_children():
                child.set_can_focus(False)
            self._formats_box.show_all()
            self._conv_stack.set_visible_child_name("ready")
            return

        if (
            state is _WorkState.RUNNING
            and self._work.kind is not None
            and self._work.target is not None
        ):
            self._run_name_lbl.set_text(called(self._work.kind, self._work.files))
            self._run_status_lbl.set_text(
                self._trouble
                or f"To {self._work.target.label}  ·  {int(self._work.part * 100)}%"
            )
            self._run_bar.set_fraction(self._work.part)
            self._conv_stack.set_visible_child_name("running")
            return

        if state is _WorkState.DONE and self._work.outcome is not None:
            outcome = self._work.outcome
            self._done_name_lbl.set_text(made_text(outcome.made))
            self._done_sub_lbl.set_text(self._trouble or rest_text(outcome))
            self._conv_stack.set_visible_child_name("done")

    # --- Widget callbacks ---

    def _on_shot_area(self, _button: Gtk.Button) -> None:
        self.schedule_screenshot(whole=False)

    def _on_shot_screen(self, _button: Gtk.Button) -> None:
        self.schedule_screenshot(whole=True)

    def _on_open_shot(self, _button: Gtk.Button, path: Path) -> None:
        if path.is_file():
            _open_uri(path.as_uri())

    def _on_open_shots_folder(self, _button: Gtk.Button) -> None:
        target_dir = self._shots[0][0].parent if self._shots else SCREENSHOTS_DIR
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.debug("screenshots folder error: %s", exc)
        _open_uri(target_dir.as_uri())

    def _on_choose_files(self, _button: Gtk.Button) -> None:
        if Gdk.Display.get_default() is None:
            return
        parent = self._widget.get_toplevel() if self._widget is not None else None
        if not isinstance(parent, Gtk.Window):
            parent = None

        dialog = Gtk.FileChooserNative.new(
            "Choose files to convert",
            parent,
            Gtk.FileChooserAction.OPEN,
            "Open",
            "Cancel",
        )
        dialog.set_select_multiple(True)
        self._choosing = True
        try:
            response = dialog.run()
            chosen = (
                list(dialog.get_filenames() or [])
                if response == Gtk.ResponseType.ACCEPT
                else []
            )
        finally:
            self._choosing = False
            dialog.destroy()

        if chosen:
            self._tools_cache = _probe_tools()
            self._take_files(chosen)

    def _on_convert_drag_motion(
        self,
        _widget: Gtk.Widget,
        ctx: Gdk.DragContext,
        _x: int,
        _y: int,
        _timestamp: int,
    ) -> bool:
        if any(atom.name() == "text/uri-list" for atom in ctx.list_targets()):
            self._set_drop_hover(True)
        return False

    def _on_convert_drag_leave(
        self,
        _widget: Gtk.Widget,
        _ctx: Gdk.DragContext,
        _timestamp: int,
    ) -> None:
        self._set_drop_hover(False)

    def _on_convert_drop(
        self,
        _widget: Gtk.Widget,
        ctx: Gdk.DragContext,
        _x: int,
        _y: int,
        selection: Gtk.SelectionData,
        _info: int,
        timestamp: int,
    ) -> None:
        self._set_drop_hover(False)
        uris = selection.get_uris() or []
        paths = _uris_to_local_paths(list(uris))
        Gtk.drag_finish(ctx, bool(paths), False, timestamp)
        if paths:
            self._tools_cache = _probe_tools()
            self._take_files(paths)

    def _on_pick_format(self, _button: Gtk.Button, target: To) -> None:
        self._start_conversion(target)

    def _on_cancel_job(self, _button: Gtk.Button) -> None:
        if self._work.state is _WorkState.RUNNING and self._work.stop_event is not None:
            self._work.stop_event.set()

    def _on_show_made(self, _button: Gtk.Button) -> None:
        if (
            self._work.state is _WorkState.DONE
            and self._work.outcome
            and self._work.outcome.made
        ):
            first = self._work.outcome.made[0]
            run_background(lambda f=first: _reveal_in_file_manager(f))

    def _on_get_libreoffice(self, _button: Gtk.Button) -> None:
        _open_uri(LIBREOFFICE_SITE)

    def _on_clear_work(self, _button: Gtk.Button) -> None:
        self._work = _ConverterWork()
        self._trouble = None
        self._refresh_converter_ui()
