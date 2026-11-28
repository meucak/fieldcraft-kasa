#!/usr/bin/env python3
"""Session & Control API manager for FieldCraft inside Kasa Docker.

Supports on-demand launch and clean immediate container shutdown when FieldCraft
is closed (either via the app's own X / File->Quit button, via TigerVNC close,
or via orphan idle timeout).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

FIELDCRAFT_BIN = os.environ.get("FIELDCRAFT_BIN", "/opt/fieldcraft/usr/bin/fieldcraft")
DEFAULT_CONTROL_PORT = int(os.environ.get("FIELDCRAFT_CONTROL_PORT", "7070"))
STATE_DIR = Path(
    os.environ.get("FIELDCRAFT_STATE_DIR", "/home/kasa/.local/share/fieldcraft")
)
EXIT_SENTINEL = STATE_DIR / ".session_exit"
LOG_FILE = Path("/tmp/fieldcraft-kasa/fieldcraft.out")
PREFERRED_START_CWD = "/home/toshi/Belgeler/3d"
FALLBACK_START_CWD = "/home/kasa"
DEFAULT_RENDER_NODE = "/dev/dri/renderD128"

GEOMETRY_EXTS = {
    ".sc",
    ".solidcraft",
    ".step",
    ".stp",
    ".iges",
    ".igs",
    ".fcstd",
    ".3dm",
    ".stl",
    ".3mf",
    ".obj",
    ".ply",
    ".gltf",
    ".glb",
    ".msh",
}


def control_call(
    method: str,
    params: Optional[dict[str, Any]] = None,
    *,
    port: int = DEFAULT_CONTROL_PORT,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send a single JSON-line RPC request to FieldCraft's loopback control server."""
    req: dict[str, Any] = {"id": 1, "method": method}
    if params is not None:
        req["params"] = params
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            line = sock.makefile("r", encoding="utf-8").readline()
            if not line:
                return {"ok": False, "error": "empty control reply"}
            return json.loads(line)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _find_fieldcraft_pid() -> Optional[int]:
    try:
        res = subprocess.run(
            ["pgrep", "-f", FIELDCRAFT_BIN],
            capture_output=True,
            text=True,
        )
        me = os.getpid()
        for line in res.stdout.splitlines():
            s = line.strip()
            if s.isdigit() and int(s) != me:
                return int(s)
    except Exception:
        pass
    return None


def write_session_exit(
    reason: str,
    *,
    returncode: Optional[int] = None,
    overwrite: bool = False,
    sentinel_path: Path = EXIT_SENTINEL,
) -> bool:
    """Atomically record why the FieldCraft session ended so Toshi never restarts a closed app."""
    if not overwrite and sentinel_path.exists():
        return False
    try:
        sentinel_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {"reason": reason, "ts": time.time()}
        if returncode is not None:
            payload["returncode"] = returncode
        tmp = sentinel_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, sentinel_path)
        return True
    except OSError:
        return False


def clear_session_exit(sentinel_path: Path = EXIT_SENTINEL) -> None:
    try:
        sentinel_path.unlink(missing_ok=True)
    except OSError:
        pass


def has_active_job(port: int = DEFAULT_CONTROL_PORT) -> bool:
    """Return True if FieldCraft currently has a background solver/mesher/open job running."""
    res = control_call("job.status", port=port, timeout=2.0)
    if not res.get("ok"):
        return False
    result = res.get("result")
    if isinstance(result, dict):
        return result.get("job") is not None
    return False


def status(port: int = DEFAULT_CONTROL_PORT) -> dict[str, Any]:
    pid = _find_fieldcraft_pid()
    xvnc_ok = (
        subprocess.run(
            ["xdpyinfo", "-display", os.environ.get("DISPLAY", ":1")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )
    control_ok = False
    busy = False
    if pid is not None:
        r = control_call("ui.inspect", port=port, timeout=2.0)
        control_ok = bool(r.get("ok"))
        if control_ok and isinstance(r.get("result"), dict):
            busy = bool(r["result"].get("busy") or r["result"].get("job"))
    return {
        "running": pid is not None,
        "pid": pid,
        "control_port": port if control_ok else None,
        "control_ok": control_ok,
        "busy": busy,
        "xvnc_ok": xvnc_ok,
    }


def build_render_env(
    base_env: Optional[dict[str, str]] = None,
    *,
    rendernode_readable: Optional[bool] = None,
) -> dict[str, str]:
    """Configure FieldCraft GPU, D-Bus Portal, and persistent state directories."""
    env = dict(os.environ if base_env is None else base_env)
    env.setdefault("DISPLAY", ":1")
    env["FIELDCRAFT_ON_KASA"] = "1"
    env.setdefault("FIELDCRAFT_CONTROL_PORT", str(DEFAULT_CONTROL_PORT))
    env.setdefault("FIELDCRAFT_RECOVERY_DIR", str(STATE_DIR / "recovery"))
    env.setdefault("FIELDCRAFT_CRASH_DIR", str(STATE_DIR / "crashes"))
    env.setdefault("XDG_RUNTIME_DIR", "/tmp/runtime-kasa")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={env['XDG_RUNTIME_DIR']}/bus")
    env.setdefault("XDG_CURRENT_DESKTOP", "GNOME")
    env.setdefault("WGPU_POWER_PREF", "high")

    if rendernode_readable is None:
        rendernode_readable = os.access(DEFAULT_RENDER_NODE, os.R_OK)

    if env.get("LIBGL_ALWAYS_SOFTWARE") == "1":
        env.setdefault("FIELDCRAFT_GPU", "software")
        return env

    if rendernode_readable:
        env.pop("LIBGL_ALWAYS_SOFTWARE", None)
        env.setdefault("WGPU_BACKEND", "gl")
    else:
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        env.setdefault("FIELDCRAFT_GPU", "software")
    return env


def wakeup_display() -> dict[str, Any]:
    """Ensure FieldCraft X11 window is unminimized, mapped, maximized, and repainted."""
    guard = "/usr/local/bin/fieldcraft-window-guard"
    if os.path.exists(guard):
        try:
            res = subprocess.run(
                [guard, "wakeup"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if res.returncode == 0 and res.stdout.strip():
                return json.loads(res.stdout.strip().splitlines()[-1])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":1")
    try:
        r = subprocess.run(
            ["xdotool", "search", "--class", "io.github.tangencylabs.fieldcraft"],
            capture_output=True,
            text=True,
            env=env,
            timeout=2.0,
        )
        wids = [w.strip() for w in r.stdout.splitlines() if w.strip().isdigit()]
        for wid in wids:
            subprocess.run(["xdotool", "windowmap", wid], env=env, timeout=2.0)
            subprocess.run(["xdotool", "windowactivate", wid], env=env, timeout=2.0)
            subprocess.run(["xdotool", "windowraise", wid], env=env, timeout=2.0)
        return {"ok": True, "wids": wids, "restored": bool(wids)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _choose_start_cwd() -> str:
    try:
        if os.path.isdir(PREFERRED_START_CWD) and os.access(PREFERRED_START_CWD, os.R_OK | os.X_OK):
            return PREFERRED_START_CWD
    except OSError:
        pass
    return FALLBACK_START_CWD if os.path.isdir(FALLBACK_START_CWD) else "/"


def open_command_for_path(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    if ext == ".fieldcraft":
        return "file.open"
    if ext in GEOMETRY_EXTS:
        return "geometry.open"
    return "file.open"


def _supervise_app(file_path: Optional[str] = None) -> int:
    """Run FieldCraft in foreground of detached supervisor; shut down container when app exits."""
    clear_session_exit()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "recovery").mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "crashes").mkdir(parents=True, exist_ok=True)

    cmd = [FIELDCRAFT_BIN, "--control", str(DEFAULT_CONTROL_PORT)]
    if file_path and os.path.exists(file_path):
        cmd.append(file_path)

    env = build_render_env()
    start_cwd = _choose_start_cwd()

    with open(LOG_FILE, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
            cwd=start_cwd,
        )
        rc = proc.wait()

    # Record clean app-initiated exit (unless stop() already recorded client_closed/idle_timeout)
    write_session_exit("app_exited", returncode=rc, overwrite=False)

    # Terminate PID 1 (entrypoint.sh) so Xvnc + Docker container exit cleanly with 0 background load
    try:
        if os.getpid() != 1:
            os.kill(1, signal.SIGTERM)
    except OSError:
        pass
    return int(rc)


def ensure(file_path: Optional[str] = None, wait_sec: float = 25.0) -> dict[str, Any]:
    clear_session_exit()
    st = status()
    if st["running"] and st["control_ok"]:
        if file_path and os.path.exists(file_path):
            cmd_id = open_command_for_path(file_path)
            control_call(
                "engine.execute",
                {"command": cmd_id, "params": {"path": file_path}, "wait": False},
            )
        wakeup_display()
        return status()

    if st["running"] and not st["control_ok"]:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            cur = status()
            if cur["control_ok"]:
                wakeup_display()
                return cur
            time.sleep(0.25)

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    sup_cmd = [sys.executable, os.path.abspath(__file__), "_supervise"]
    if file_path and os.path.exists(file_path):
        sup_cmd.append(file_path)

    subprocess.Popen(
        sup_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        cur = status()
        if cur["running"] and cur["control_ok"]:
            wakeup_display()
            return cur
        time.sleep(0.25)
    wakeup_display()
    return status()


def save() -> dict[str, Any]:
    return control_call("engine.execute", {"command": "file.save", "params": {}}, timeout=5.0)


def stop(
    *,
    save_first: bool = True,
    reason: str = "client_closed",
    shutdown_container: bool = True,
) -> dict[str, Any]:
    write_session_exit(reason, overwrite=False)
    pid = _find_fieldcraft_pid()
    save_res = None
    stopped = False
    forced = False

    if pid is not None:
        if save_first:
            save_res = save()

        # Ask FieldCraft cleanly via control protocol AND SIGTERM (triggers clean on_exit + autosave)
        control_call("app.quit", timeout=1.5)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            stopped = True

        if not stopped:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if _find_fieldcraft_pid() is None:
                    stopped = True
                    break
                time.sleep(0.15)

        if not stopped:
            # Second SIGTERM per FieldCraft terminate.rs immediately ends a window blocked on modal prompt
            forced = True
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                stopped = True
            deadline = time.monotonic() + 2.0
            while not stopped and time.monotonic() < deadline:
                if _find_fieldcraft_pid() is None:
                    stopped = True
                    break
                time.sleep(0.15)

        if not stopped:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stopped = True

    if shutdown_container and os.getpid() != 1:
        try:
            os.kill(1, signal.SIGTERM)
        except OSError:
            pass

    return {
        "ok": True,
        "stopped": stopped,
        "forced": forced,
        "reason": reason,
        "save": save_res,
    }


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "status":
        print(json.dumps(status()))
        return 0
    if action == "ensure":
        fp = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None
        res = ensure(fp)
        print(json.dumps(res))
        return 0 if res.get("running") else 1
    if action == "_supervise":
        fp = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None
        return _supervise_app(fp)
    if action == "save":
        res = save()
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if action == "wakeup":
        res = wakeup_display()
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if action == "has-job":
        busy = has_active_job()
        print(json.dumps({"ok": True, "busy": busy}))
        return 0
    if action == "stop":
        args = sys.argv[2:]
        no_save = "--no-save" in args
        no_container_kill = "--no-container-kill" in args
        reason = "client_closed"
        for i, a in enumerate(args):
            if a == "--reason" and i + 1 < len(args):
                reason = args[i + 1]
        res = stop(
            save_first=not no_save,
            reason=reason,
            shutdown_container=not no_container_kill,
        )
        print(json.dumps(res))
        return 0
    print(f"Unknown action: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
