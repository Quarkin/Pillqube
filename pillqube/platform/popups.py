"""Live system popup watchers (audio, mic, Caps Lock, brightness, Wi-Fi, Bluetooth)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib

logger = logging.getLogger(__name__)

_PACTL_EVENT_RE = re.compile(r"^Event 'change' on (sink|source|server)\b")
_PCT_RE = re.compile(r"(\d+)%")
_POWERED_RE = re.compile(r"Powered:\s*(yes|no)", re.IGNORECASE)

_BRIGHTNESS_POLL_S = 0.75
_AUDIO_DEBOUNCE_S = 0.08
_WIFI_DEBOUNCE_S = 0.25
_BT_DEBOUNCE_S = 0.25
_RESTART_BACKOFF_S = 3.0


def _cmd_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: float = 1.5) -> tuple[bool, str]:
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


def _read_audio_state() -> tuple[Optional[tuple[int, bool]], Optional[bool]]:
    vol_state: Optional[tuple[int, bool]] = None
    ok_v, v_out = _run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    ok_m, m_out = _run_cmd(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if ok_v:
        match = _PCT_RE.search(v_out)
        if match:
            pct = max(0, min(150, int(match.group(1))))
            muted = ok_m and ("yes" in m_out.lower())
            vol_state = (pct, muted)

    mic_muted: Optional[bool] = None
    ok_ds, ds_out = _run_cmd(["pactl", "get-default-source"])
    default_src = ds_out.strip() if ok_ds else ""
    if default_src and not default_src.endswith(".monitor"):
        ok_sm, sm_out = _run_cmd(["pactl", "get-source-mute", "@DEFAULT_SOURCE@"])
        if ok_sm:
            mic_muted = "yes" in sm_out.lower()

    return (vol_state, mic_muted)


def _read_backlight_percent() -> Optional[int]:
    base = Path("/sys/class/backlight")
    if not base.is_dir():
        return None
    try:
        entries = sorted(p for p in base.iterdir() if p.is_dir())
    except OSError:
        return None
    for dev in entries:
        try:
            cur = float((dev / "brightness").read_text(encoding="ascii").strip())
            max_b = float((dev / "max_brightness").read_text(encoding="ascii").strip())
            if max_b > 0:
                return max(0, min(100, round((cur / max_b) * 100.0)))
        except (OSError, ValueError):
            continue
    return None


def _read_wifi_enabled() -> Optional[bool]:
    ok, out = _run_cmd(["nmcli", "radio", "wifi"])
    if not ok:
        return None
    val = out.strip().lower()
    if val == "enabled":
        return True
    if val == "disabled":
        return False
    return None


def _read_bt_powered() -> Optional[bool]:
    ok, out = _run_cmd(["bluetoothctl", "show"])
    if not ok or "No default controller" in out:
        return None
    match = _POWERED_RE.search(out)
    if not match:
        return None
    return match.group(1).lower() == "yes"


def _volume_icon_name(pct: int, muted: bool) -> str:
    if muted or pct <= 0:
        return "audio-volume-muted-symbolic"
    if pct < 34:
        return "audio-volume-low-symbolic"
    if pct < 67:
        return "audio-volume-medium-symbolic"
    return "audio-volume-high-symbolic"


class SystemPopupWatcher:
    """Streams Linux hardware/system state changes and reports popups on the GTK UI thread."""

    def __init__(
        self,
        on_popup: Callable[[str, str, str, str, Optional[float]], None],
        is_muted: Callable[[], bool],
    ) -> None:
        # on_popup(kind, title, body, icon_name, level_0_to_1_or_none)
        self._on_popup = on_popup
        self._is_muted = is_muted
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._procs: list[subprocess.Popen[str]] = []
        self._threads: list[threading.Thread] = []

        self._keymap: Optional[Gdk.Keymap] = None
        self._keymap_handler_id: Optional[int] = None
        self._caps_state: Optional[bool] = None

    def start(self) -> None:
        self._stop_event.clear()
        self._start_caps_lock_watcher()

        if shutil.which("pactl"):
            self._spawn_thread(self._audio_loop, "pillqube-popup-audio")

        if _read_backlight_percent() is not None:
            self._spawn_thread(self._brightness_loop, "pillqube-popup-bright")

        if shutil.which("nmcli"):
            self._spawn_thread(self._wifi_loop, "pillqube-popup-wifi")

        if shutil.which("gdbus") and shutil.which("bluetoothctl"):
            self._spawn_thread(self._bt_loop, "pillqube-popup-bt")

    def stop(self) -> None:
        self._stop_event.set()
        if self._keymap is not None and self._keymap_handler_id is not None:
            try:
                self._keymap.disconnect(self._keymap_handler_id)
            except Exception:  # noqa: BLE001
                pass
            self._keymap_handler_id = None
            self._keymap = None

        with self._lock:
            procs = list(self._procs)
            self._procs.clear()
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass
        for proc in procs:
            try:
                proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            except OSError:
                pass

    def _spawn_thread(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _register_proc(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._procs.append(proc)

    def _unregister_proc(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            if proc in self._procs:
                self._procs.remove(proc)

    def _emit(
        self,
        kind: str,
        title: str,
        body: str,
        icon_name: str,
        level: Optional[float] = None,
    ) -> None:
        if self._stop_event.is_set() or self._is_muted():
            return
        GLib.idle_add(
            lambda k=kind, t=title, b=body, ic=icon_name, lv=level: (
                self._on_popup(k, t, b, ic, lv),
                False,
            )[1]
        )

    # --- Caps Lock (event-driven via Gdk.Keymap) ---

    def _start_caps_lock_watcher(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        try:
            keymap = Gdk.Keymap.get_for_display(display)
        except Exception:  # noqa: BLE001
            return
        if keymap is None:
            return
        self._keymap = keymap
        self._caps_state = bool(keymap.get_caps_lock_state())
        self._keymap_handler_id = keymap.connect("state-changed", self._on_keymap_changed)

    def _on_keymap_changed(self, keymap: Gdk.Keymap) -> None:
        if self._stop_event.is_set():
            return
        cur = bool(keymap.get_caps_lock_state())
        if self._caps_state is not None and cur != self._caps_state:
            self._caps_state = cur
            title = "Caps Lock On" if cur else "Caps Lock Off"
            icon = "changes-allow-symbolic" if cur else "changes-prevent-symbolic"
            self._emit("caps_lock", title, "", icon, None)
        else:
            self._caps_state = cur

    # --- Audio volume & microphone mute (event-driven via pactl subscribe) ---

    def _audio_loop(self) -> None:
        last_vol, last_mic = _read_audio_state()
        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    ["pactl", "subscribe"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_cmd_env(),
                    bufsize=1,
                )
            except (FileNotFoundError, OSError):
                return
            self._register_proc(proc)
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    if not _PACTL_EVENT_RE.match(line.strip()):
                        continue
                    if self._stop_event.wait(_AUDIO_DEBOUNCE_S):
                        break
                    cur_vol, cur_mic = _read_audio_state()
                    if cur_vol is not None and last_vol is not None and cur_vol != last_vol:
                        pct, muted = cur_vol
                        body = "Muted" if muted else f"{pct}%"
                        self._emit(
                            "volume",
                            "Volume",
                            body,
                            _volume_icon_name(pct, muted),
                            0.0 if muted else min(1.0, pct / 100.0),
                        )
                    if cur_mic is not None and last_mic is not None and cur_mic != last_mic:
                        self._emit(
                            "mic",
                            "Microphone Muted" if cur_mic else "Microphone On",
                            "",
                            "microphone-sensitivity-muted-symbolic"
                            if cur_mic
                            else "audio-input-microphone-symbolic",
                            None,
                        )
                    if cur_vol is not None:
                        last_vol = cur_vol
                    if cur_mic is not None:
                        last_mic = cur_mic
            finally:
                self._unregister_proc(proc)
                try:
                    proc.terminate()
                except OSError:
                    pass
            if not self._stop_event.is_set():
                self._stop_event.wait(_RESTART_BACKOFF_S)

    # --- Screen brightness (sysfs polling; skipped completely on desktops without backlight) ---

    def _brightness_loop(self) -> None:
        last_pct = _read_backlight_percent()
        while not self._stop_event.is_set():
            if self._stop_event.wait(_BRIGHTNESS_POLL_S):
                break
            cur_pct = _read_backlight_percent()
            if cur_pct is not None and last_pct is not None and cur_pct != last_pct:
                self._emit(
                    "brightness",
                    "Brightness",
                    f"{cur_pct}%",
                    "display-brightness-symbolic",
                    min(1.0, cur_pct / 100.0),
                )
            if cur_pct is not None:
                last_pct = cur_pct

    # --- Wi-Fi toggle (event-driven via nmcli monitor) ---

    def _wifi_loop(self) -> None:
        last_on = _read_wifi_enabled()
        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    ["nmcli", "monitor"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_cmd_env(),
                    bufsize=1,
                )
            except (FileNotFoundError, OSError):
                return
            self._register_proc(proc)
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    low = line.lower()
                    if "wifi" not in low and "wireless" not in low and "connectivity" not in low:
                        continue
                    if self._stop_event.wait(_WIFI_DEBOUNCE_S):
                        break
                    cur_on = _read_wifi_enabled()
                    if cur_on is not None and last_on is not None and cur_on != last_on:
                        self._emit(
                            "wifi",
                            "Wi-Fi On" if cur_on else "Wi-Fi Off",
                            "",
                            "network-wireless-symbolic"
                            if cur_on
                            else "network-wireless-offline-symbolic",
                            None,
                        )
                    if cur_on is not None:
                        last_on = cur_on
            finally:
                self._unregister_proc(proc)
                try:
                    proc.terminate()
                except OSError:
                    pass
            if not self._stop_event.is_set():
                self._stop_event.wait(_RESTART_BACKOFF_S)

    # --- Bluetooth adapter toggle (event-driven via BlueZ D-Bus monitor) ---

    def _bt_loop(self) -> None:
        last_on = _read_bt_powered()
        if last_on is None:
            return
        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    ["gdbus", "monitor", "--system", "--dest", "org.bluez"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_cmd_env(),
                    bufsize=1,
                )
            except (FileNotFoundError, OSError):
                return
            self._register_proc(proc)
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    if "org.bluez.Adapter1" not in line and "'Powered'" not in line:
                        continue
                    if self._stop_event.wait(_BT_DEBOUNCE_S):
                        break
                    cur_on = _read_bt_powered()
                    if cur_on is not None and last_on is not None and cur_on != last_on:
                        self._emit(
                            "bluetooth",
                            "Bluetooth On" if cur_on else "Bluetooth Off",
                            "",
                            "bluetooth-active-symbolic"
                            if cur_on
                            else "bluetooth-disabled-symbolic",
                            None,
                        )
                    if cur_on is not None:
                        last_on = cur_on
            finally:
                self._unregister_proc(proc)
                try:
                    proc.terminate()
                except OSError:
                    pass
            if not self._stop_event.is_set():
                self._stop_event.wait(_RESTART_BACKOFF_S)
