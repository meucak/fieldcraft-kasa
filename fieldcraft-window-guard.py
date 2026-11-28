#!/usr/bin/env python3
"""
fieldcraft-window-guard: Lightweight X11 Window Guardian + VNC Connect Wakeup
+ Orphan Idle Auto-Shutdown daemon for the FieldCraft Kasa Docker container.

Responsibilities:
1. Prevents minimize-to-black-screen when clicking FieldCraft's client-side minimize
   button inside Xvnc (where there is no taskbar to restore an iconified window).
2. Forces X11 Expose + harmless 1px pointer nudge whenever a TigerVNC client
   connects/reconnects so reactive egui/wgpu presents a fresh frame immediately.
3. Protects open GTK FileChooser / Save dialogs (`xdg-desktop-portal-gtk` or `zenity`)
   so FieldCraft never raises over and buries an active file dialog.
4. Enforces zero background residency on Kasa: if 0 VNC clients are connected for
   `FIELDCRAFT_IDLE_SHUTDOWN_SEC` seconds (default 180s) AND no solver/mesher job is
   running, gracefully saves/quits FieldCraft and stops the container.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

DISPLAY_NAME = os.environ.get("DISPLAY", ":1")
XVNC_LOG = Path(os.environ.get("FIELDCRAFT_XVNC_LOG", "/tmp/fieldcraft-kasa/xvnc.log"))
VNC_PORT = int(os.environ.get("FIELDCRAFT_VNC_PORT", "5902"))
IDLE_SHUTDOWN_SEC = int(os.environ.get("FIELDCRAFT_IDLE_SHUTDOWN_SEC", "180"))
FIELDCRAFT_CLASSES = (
    "io.github.tangencylabs.fieldcraft",
    "fieldcraft",
)
DIALOG_CLASSES = (
    "xdg-desktop-portal-gtk",
    "Xdg-desktop-portal-gtk",
    "zenity",
    "Zenity",
)
IS_VIEWABLE = 2  # X11 MapState IsViewable


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _X11Helper:
    """Thin ctypes wrapper around libX11 for zero-fork map_state checks & Expose events."""

    def __init__(self, display_name: str = DISPLAY_NAME) -> None:
        self.display_name = display_name
        self._lib = None
        self._dpy = None
        lib_path = ctypes.util.find_library("X11") or "libX11.so.6"
        try:
            lib = ctypes.CDLL(lib_path)
            lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
            lib.XCloseDisplay.restype = ctypes.c_int
            lib.XGetWindowAttributes.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(_XWindowAttributes),
            ]
            lib.XGetWindowAttributes.restype = ctypes.c_int
            lib.XClearArea.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.c_uint,
                ctypes.c_int,
            ]
            lib.XClearArea.restype = ctypes.c_int
            lib.XFlush.argtypes = [ctypes.c_void_p]
            lib.XFlush.restype = ctypes.c_int
            lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XSync.restype = ctypes.c_int
            self._lib = lib
        except OSError:
            self._lib = None

    def _ensure_dpy(self) -> Optional[int]:
        if self._lib is None:
            return None
        if self._dpy is None:
            self._dpy = self._lib.XOpenDisplay(self.display_name.encode("utf-8"))
        return self._dpy

    def close(self) -> None:
        if self._lib is not None and self._dpy:
            try:
                self._lib.XCloseDisplay(self._dpy)
            except Exception:
                pass
            self._dpy = None

    def get_map_state(self, wid: int) -> Optional[int]:
        dpy = self._ensure_dpy()
        if not dpy or self._lib is None:
            return None
        attrs = _XWindowAttributes()
        ok = self._lib.XGetWindowAttributes(dpy, ctypes.c_ulong(wid), ctypes.byref(attrs))
        if not ok:
            return None
        return int(attrs.map_state)

    def send_expose(self, wid: int) -> bool:
        dpy = self._ensure_dpy()
        if not dpy or self._lib is None:
            return False
        try:
            self._lib.XClearArea(dpy, ctypes.c_ulong(wid), 0, 0, 0, 0, 1)
            self._lib.XSync(dpy, 0)
            return True
        except Exception:
            return False


def count_established_vnc_clients(
    port: int = VNC_PORT,
    proc_files: tuple[Path, ...] = (Path("/proc/net/tcp"), Path("/proc/net/tcp6")),
) -> int:
    """Count ESTABLISHED TCP connections on the container's Xvnc port with zero forks."""
    port_suffix = f":{port:04X}"
    count = 0
    for pf in proc_files:
        try:
            lines = pf.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            parts = line.split()
            if (
                len(parts) >= 4
                and parts[1].upper().endswith(port_suffix)
                and parts[3].upper() == "01"
            ):
                count += 1
    return count


def _run_x(args: list[str], display: str = DISPLAY_NAME, timeout: float = 2.0) -> tuple[int, str]:
    env = dict(os.environ)
    env["DISPLAY"] = display
    try:
        res = subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout)
        return res.returncode, res.stdout
    except Exception:
        return 1, ""


def find_fieldcraft_wids(display: str = DISPLAY_NAME) -> list[int]:
    seen: set[int] = set()
    wids: list[int] = []
    for cls in FIELDCRAFT_CLASSES:
        rc, out = _run_x(["xdotool", "search", "--class", cls], display=display)
        if rc != 0:
            continue
        for line in out.splitlines():
            s = line.strip()
            if s.isdigit():
                wid = int(s)
                if wid not in seen:
                    seen.add(wid)
                    wids.append(wid)
        if wids:
            break
    return wids


def find_dialog_wids(display: str = DISPLAY_NAME) -> list[int]:
    """Find visible portal/zenity file dialog windows so we never bury them beneath FieldCraft."""
    seen: set[int] = set()
    wids: list[int] = []
    for cls in DIALOG_CLASSES:
        rc, out = _run_x(["xdotool", "search", "--onlyvisible", "--class", cls], display=display)
        if rc != 0:
            continue
        for line in out.splitlines():
            s = line.strip()
            if s.isdigit():
                wid = int(s)
                if wid not in seen:
                    seen.add(wid)
                    wids.append(wid)
    return wids


def get_display_geometry(display: str = DISPLAY_NAME) -> tuple[Optional[int], Optional[int]]:
    rc, out = _run_x(["xdotool", "getdisplaygeometry"], display=display)
    if rc == 0:
        parts = out.strip().split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
    return None, None


def is_window_hidden_or_iconic(wid: int, display: str = DISPLAY_NAME, x11: Optional[_X11Helper] = None) -> bool:
    if x11 is not None:
        ms = x11.get_map_state(wid)
        if ms is not None and ms != IS_VIEWABLE:
            return True
    rc, out = _run_x(["xprop", "-id", str(wid), "WM_STATE", "_NET_WM_STATE"], display=display)
    if rc != 0:
        return False
    if "Iconic" in out or "_NET_WM_STATE_HIDDEN" in out:
        return True
    return False


def _nudge_pointer(display: str = DISPLAY_NAME) -> None:
    """Harmless 1px pointer nudge + immediate restore so reactive egui/winit presents a fresh frame."""
    rc, out = _run_x(["xdotool", "getmouselocation", "--shell"], display=display)
    if rc != 0:
        return
    kv: dict[str, int] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            try:
                kv[k.strip()] = int(v.strip())
            except ValueError:
                pass
    x = kv.get("X", 200)
    y = kv.get("Y", 200)
    nx = x + 1 if x < 1200 else max(0, x - 1)
    _run_x(["xdotool", "mousemove", "--sync", str(nx), str(y)], display=display)
    _run_x(["xdotool", "mousemove", "--sync", str(x), str(y)], display=display)


def ensure_window_visible(
    display: str = DISPLAY_NAME,
    *,
    force_redraw: bool = False,
    x11: Optional[_X11Helper] = None,
) -> dict:
    """Guarantee FieldCraft window is mapped, unminimized, sized to display, and repainted,
    while keeping any open FileChooser/Save dialog raised and focused on top."""
    wids = find_fieldcraft_wids(display=display)
    if not wids:
        return {"ok": True, "wids": [], "restored": False, "redrawn": False, "dialog_wids": []}

    root_w, root_h = get_display_geometry(display=display)
    dialog_wids = find_dialog_wids(display=display)
    own_x11 = x11 is None
    helper = x11 if x11 is not None else _X11Helper(display)
    restored = False
    redrawn = False

    try:
        for wid in wids:
            hidden = is_window_hidden_or_iconic(wid, display=display, x11=helper)
            if hidden or force_redraw:
                if hidden:
                    restored = True
                    _run_x(["xdotool", "windowmap", str(wid)], display=display)
                if not dialog_wids:
                    _run_x(["xdotool", "windowactivate", str(wid)], display=display)
                    _run_x(["xdotool", "windowraise", str(wid)], display=display)
                if root_w and root_h:
                    _run_x(
                        ["xdotool", "windowmove", str(wid), "0", "0", "windowsize", str(wid), str(root_w), str(root_h)],
                        display=display,
                    )
                helper.send_expose(wid)
                redrawn = True
        for dwid in dialog_wids:
            _run_x(["xdotool", "windowraise", str(dwid)], display=display)
            _run_x(["xdotool", "windowactivate", str(dwid)], display=display)
            helper.send_expose(dwid)
        if restored or force_redraw:
            _nudge_pointer(display=display)
    finally:
        if own_x11:
            helper.close()

    return {
        "ok": True,
        "wids": wids,
        "restored": restored,
        "redrawn": redrawn,
        "dialog_wids": dialog_wids,
    }


def _has_active_job() -> bool:
    try:
        res = subprocess.run(
            ["/usr/local/bin/kasa-session-ctl", "has-job"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip().splitlines()[-1])
            return bool(data.get("busy"))
    except Exception:
        pass
    return False


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[fieldcraft-window-guard {ts}] {msg}", flush=True)


def run_daemon() -> int:
    stop_event = threading.Event()
    wakeup_event = threading.Event()
    lock = threading.Lock()
    x11 = _X11Helper(DISPLAY_NAME)

    def _handle_sig(_signum, _frame) -> None:
        stop_event.set()
        wakeup_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def tail_xvnc_log() -> None:
        """Trigger immediate unminimize + redraw whenever a VNC viewer connects/reconnects."""
        pos = 0
        inode = None
        if XVNC_LOG.exists():
            try:
                st = XVNC_LOG.stat()
                pos = st.st_size
                inode = st.st_ino
            except OSError:
                pass
        while not stop_event.is_set():
            try:
                if XVNC_LOG.exists():
                    st = XVNC_LOG.stat()
                    if inode != st.st_ino or st.st_size < pos:
                        pos = 0
                        inode = st.st_ino
                    if st.st_size > pos:
                        with open(XVNC_LOG, "r", encoding="utf-8", errors="ignore") as fh:
                            fh.seek(pos)
                            chunk = fh.read()
                            pos = fh.tell()
                        if (
                            "Server default pixel format" in chunk
                            or "Connections: Accepted:" in chunk
                            or "Enabling continuous updates" in chunk
                        ):
                            _log("VNC client connected — scheduling wakeup/redraw")
                            wakeup_event.set()
            except Exception:
                pass
            stop_event.wait(0.25)

    def wakeup_worker() -> None:
        while not stop_event.is_set():
            wakeup_event.wait(timeout=1.0)
            if stop_event.is_set():
                break
            if not wakeup_event.is_set():
                continue
            wakeup_event.clear()
            for delay in (0.15, 0.55):
                if stop_event.wait(delay):
                    return
                with lock:
                    res = ensure_window_visible(DISPLAY_NAME, force_redraw=True, x11=x11)
                    if res.get("restored"):
                        _log(f"Restored minimized FieldCraft on VNC connect: {res['wids']}")

    def idle_shutdown_worker() -> None:
        """Stop container automatically if orphaned with 0 VNC clients and no active solver job."""
        if IDLE_SHUTDOWN_SEC <= 0:
            return
        idle_since: Optional[float] = None
        while not stop_event.is_set():
            clients = count_established_vnc_clients(VNC_PORT)
            if clients > 0:
                idle_since = None
            else:
                now = time.monotonic()
                if idle_since is None:
                    idle_since = now
                elif (now - idle_since) >= IDLE_SHUTDOWN_SEC:
                    if _has_active_job():
                        _log("0 VNC clients, but active solver/mesher job running — deferring shutdown")
                        idle_since = now - max(0.0, IDLE_SHUTDOWN_SEC - 30.0)
                    else:
                        _log(f"No VNC clients for {IDLE_SHUTDOWN_SEC}s — triggering clean idle shutdown")
                        subprocess.run(
                            ["/usr/local/bin/kasa-session-ctl", "stop", "--reason", "idle_timeout"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=12.0,
                        )
                        return
            stop_event.wait(5.0)

    t_log = threading.Thread(target=tail_xvnc_log, daemon=True)
    t_wake = threading.Thread(target=wakeup_worker, daemon=True)
    t_idle = threading.Thread(target=idle_shutdown_worker, daemon=True)
    t_log.start()
    t_wake.start()
    t_idle.start()

    _log(
        f"Started on DISPLAY={DISPLAY_NAME} (watching FieldCraft minimize, VNC connects, "
        f"idle_shutdown={IDLE_SHUTDOWN_SEC}s)"
    )

    cached_wids: list[int] = []
    last_scan = 0.0

    try:
        while not stop_event.is_set():
            now = time.monotonic()
            if not cached_wids or (now - last_scan) >= 2.0:
                cached_wids = find_fieldcraft_wids(DISPLAY_NAME)
                last_scan = now

            needs_restore = False
            for wid in cached_wids:
                ms = x11.get_map_state(wid)
                if ms is None:
                    cached_wids = []
                    break
                if ms != IS_VIEWABLE:
                    needs_restore = True
                    break

            if needs_restore:
                with lock:
                    res = ensure_window_visible(DISPLAY_NAME, force_redraw=True, x11=x11)
                    if res.get("restored"):
                        _log(f"Blocked minimize/unmap — immediately restored FieldCraft {res['wids']}")
                        stop_event.wait(0.2)
                        ensure_window_visible(DISPLAY_NAME, force_redraw=True, x11=x11)

            stop_event.wait(0.25)
    finally:
        x11.close()
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "wakeup":
        res = ensure_window_visible(DISPLAY_NAME, force_redraw=True)
        print(json.dumps(res))
        return 0
    return run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
