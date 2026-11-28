#!/usr/bin/env python3
"""
fieldcraft-ai-panel: Native GTK3 Docked AI Agent Chat Sidebar for FieldCraft Remote.

Brings SolidCraft-style in-window AI engineering right into FieldCraft Remote:
- Collapsed state: sleek compact teal pill (`✦ AI Asistan`) parked cleanly in the
  empty bottom-right corner of FieldCraft's History bar (zero viewport obstruction).
- Expanded state (click pill or press Ctrl+Shift+A): docks a 380px right sidebar
  while `fieldcraft-window-guard` tiles FieldCraft to `(W - 380) × H` (>= 960px min).
- Lazily spawns Kasa's `/home/kasa/.local/bin/agy acp` connected live to FieldCraft's
  MCP server (`--connect 127.0.0.1:7070`) so every mesh, material, load, solve,
  contour, and save executes live on screen.
- Streams responses token-by-token, renders live MCP tool-call status pills, lets the
  user switch Gemini models (`session/set_model`), cancel mid-turn (`session/cancel`
  + `job.cancel`), and shuts down cleanly when the container closes.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

STATE_FILE = Path(os.environ.get("FIELDCRAFT_AI_STATE", "/tmp/fieldcraft-kasa/ai-panel.json"))
PID_FILE = Path("/tmp/fieldcraft-kasa/ai-panel.pid")
GUARD_PID_FILE = Path("/tmp/fieldcraft-kasa/window-guard.pid")
AGY_BIN = os.environ.get("FIELDCRAFT_AGY_BIN", "/home/kasa/.local/bin/agy")
SOLIDCRAFT_CLI_BIN = os.environ.get("FIELDCRAFT_SOLIDCRAFT_CLI", "/usr/local/bin/solidcraft-cli")
CONTROL_PORT = int(os.environ.get("FIELDCRAFT_CONTROL_PORT", "7070"))
PREFERRED_CWD = "/home/toshi/Belgeler/3d"
FALLBACK_CWD = "/home/kasa"
DEFAULT_SIDEBAR_WIDTH = 380
PILL_WIDTH = 112
PILL_HEIGHT = 26

SYSTEM_PROMPT_APPEND = (
    "You are the live FieldCraft AI assistant docked inside FieldCraft Remote on Kasa. "
    "The `fieldcraft` MCP server is connected LIVE to the open FieldCraft window on 127.0.0.1:7070, "
    "so every open, mesh, model setup, solve, show_results, screenshot, and save updates the user's "
    "visible viewport immediately. "
    "When the `solidcraft` MCP server is available (headless SolidCraft CAD engine), you can directly "
    "draw and model brand-new parametric 3D CAD parts from scratch on request (cubes, brackets, plates, "
    "holes, fillets, flanges, enclosures, load pads, etc.): "
    "1) Follow the `solidcraft-modeling` skill to build the part in SolidCraft and verify with `measure`. "
    "2) Call `body_topology` on the body to note the 0-based index of each face (e.g. face 0, 1, 2...). "
    "3) IMPORTANT compatibility rule: SolidCraft 0.45 writes `.sc` format 63 whereas FieldCraft 0.8.1 "
    "reads `.solidcraft` up to format 57; therefore ALWAYS export from SolidCraft with "
    "`export {\"path\": \"...3mf\", \"format\": \"3mf-tagged\"}` (and optionally also `save` `.sc` if "
    "the user wants an editable CAD copy under `/home/toshi/Belgeler/3d/`). "
    "4) Open that `.3mf` LIVE in FieldCraft via `fieldcraft` `open` (`geometry.import.mesh`), then mesh "
    "it with `surface: 0` (e.g. `mesh` `hex` or `tet` with `{\"surface\": 0, \"size\": ..., \"order\": ...}`). "
    "5) In `model.set.create`, the whole body is `{\"body\": \"<BodyName>\"}` and each tagged 3MF face is "
    "referenced by its 0-based string index matching `body_topology` (`{\"body\": \"<BodyName>\", \"face\": \"0\"}`, "
    "`\"1\"`, `\"2\"`, ...); verify sets with `model.set.resolve`, then define material, section, BCs, "
    "loads, step, `check_model`, `solve`, and `show_results` live on screen. "
    "For simple pure rectangular hex blocks without a CAD file, FieldCraft's native `mesh.block` also works. "
    "Toshi's 3D CAD & CAE files live under /home/toshi/Belgeler/3d and /home/toshi/Desktop. "
    "Verify units and physical plausibility, and respond concisely in the user's language "
    "(Turkish if they write Turkish)."
)

STARTER_PROMPTS = [
    (
        "Parça çiz + statik analiz yap",
        "100x20x10 mm C45 çelik konsol kirişi SolidCraft ile çizip kaydet, FieldCraft'ta canlı aç, hex mesh at, bir ucunu sabitleyip diğer ucuna 500 N yük uygula, statik çöz ve von Mises gerilmesini göster.",
    ),
    ("Mevcut modeli incele", "Açık olan FieldCraft modelini inspect_model ile incele ve mevcut durumunu kısaca özetle."),
    ("Cantilever örneğini çöz", "Cantilever örneğini aç (file.sample cantilever), statik olarak çöz ve von Mises gerilmesini deforme şekil üzerinde göster, maksimum gerilme ve yer değiştirmeyi özetle."),
    ("Toshi 3D dosyalarını listele", "/home/toshi/Belgeler/3d klasöründeki SolidCraft (.sc/.solidcraft), STEP, STL ve FieldCraft dosyalarını listele."),
]


def build_session_mcp_servers(solidcraft_bin: str = SOLIDCRAFT_CLI_BIN) -> list[dict[str, Any]]:
    """Attach headless SolidCraft CAD MCP server to the ACP session when available."""
    if solidcraft_bin and os.path.isfile(solidcraft_bin) and os.access(solidcraft_bin, os.X_OK):
        return [
            {
                "name": "solidcraft",
                "command": solidcraft_bin,
                "args": ["mcp", "--headless", "--allow-any-path", "--compact"],
                "env": [],
            }
        ]
    return []


def select_permission_option_id(options: list[dict[str, Any]]) -> str:
    """Choose the best allow option from an ACP `session/request_permission` prompt."""
    for preferred_kind in ("allow_always", "allow_once"):
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == preferred_kind and opt.get("optionId"):
                return str(opt["optionId"])
    for opt in options:
        if isinstance(opt, dict):
            oid = str(opt.get("optionId", ""))
            if "allow" in oid.lower():
                return oid
    if options and isinstance(options[0], dict) and options[0].get("optionId"):
        return str(options[0]["optionId"])
    return "allow_once"


def write_panel_state(is_open: bool, width: int = DEFAULT_SIDEBAR_WIDTH) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {"open": bool(is_open), "width": int(width) if is_open else 0, "ts": time.time()}
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass
    _signal_window_guard()


def _signal_window_guard() -> None:
    try:
        if GUARD_PID_FILE.exists():
            pid = int(GUARD_PID_FILE.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGUSR1)
    except Exception:
        pass


def _cancel_fieldcraft_job() -> None:
    try:
        with socket.create_connection(("127.0.0.1", CONTROL_PORT), timeout=1.5) as sock:
            sock.sendall(b'{"id":1,"method":"job.cancel"}\n')
            sock.makefile("r", encoding="utf-8").readline()
    except Exception:
        pass


def _choose_cwd() -> str:
    try:
        if os.path.isdir(PREFERRED_CWD) and os.access(PREFERRED_CWD, os.R_OK | os.X_OK):
            return PREFERRED_CWD
    except OSError:
        pass
    return FALLBACK_CWD if os.path.isdir(FALLBACK_CWD) else "/"


class AcpClient:
    """Thread-safe JSON-RPC 2.0 ACP client driving Kasa's `agy acp` subprocess."""

    def __init__(self, on_event: Callable[[dict[str, Any]], None]) -> None:
        self._on_event = on_event
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._session_id: Optional[str] = None
        self._models: list[dict[str, str]] = []
        self._current_model_id: Optional[str] = None
        self._ready = False
        self._starting = False
        self._closing = False
        self._last_stderr: deque[str] = deque(maxlen=12)

    @property
    def is_ready(self) -> bool:
        return self._ready and self._proc is not None and self._proc.poll() is None

    def _emit(self, event_type: str, /, **kwargs: Any) -> None:
        try:
            payload = dict(kwargs)
            payload["type"] = event_type
            self._on_event(payload)
        except Exception:
            pass

    def _fail_all_pending(self, message: str) -> None:
        with self._lock:
            queues = list(self._pending.values())
            self._pending.clear()
        for q in queues:
            try:
                q.put_nowait({"error": message})
            except Exception:
                pass

    def _send_raw(self, obj: dict[str, Any]) -> None:
        with self._lock:
            if self._proc is None or self._proc.stdin is None:
                raise RuntimeError("ACP process not running")
            data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
            self._proc.stdin.write(data)
            self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = q
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return q.get(timeout=timeout)
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def start(self) -> None:
        if self.is_ready or (self._starting and self._proc is not None and self._proc.poll() is None):
            return
        self.stop()
        self._closing = False
        agy = AGY_BIN if os.path.exists(AGY_BIN) else shutil.which("agy")
        if not agy:
            self._emit("status", state="error", text="AGY bulunamadı")
            return

        self._starting = True
        self._last_stderr.clear()
        self._emit("status", state="busy", text="AGY ACP bağlanıyor…")
        env = dict(os.environ)
        env.setdefault("HOME", "/home/kasa")
        proc = subprocess.Popen(
            [agy, "acp", "--dangerously-skip-permissions"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        with self._lock:
            self._proc = proc
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_loop, args=(proc,), daemon=True).start()
        threading.Thread(target=self._init_session_worker, args=(proc,), daemon=True).start()

    def _drain_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        """Continuously drain child stderr so the 64KB pipe buffer can never deadlock `agy acp`."""
        if proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="ignore").rstrip()
                if not line:
                    continue
                self._last_stderr.append(line)
                try:
                    sys.stderr.write(f"[agy-acp] {line}\n")
                    sys.stderr.flush()
                except Exception:
                    pass
        except Exception:
            pass

    def _handle_message(self, msg: dict[str, Any]) -> None:
        # Reply to one of our requests
        if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
            req_id = msg["id"]
            with self._lock:
                q = self._pending.get(req_id)
            if q is not None:
                q.put(msg)
            return

        # Server -> client permission prompt: auto-approve seamlessly
        if "id" in msg and msg.get("method") == "session/request_permission":
            opts = msg.get("params", {}).get("options", [])
            opt_id = select_permission_option_id(opts if isinstance(opts, list) else [])
            try:
                self._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": opt_id}},
                    }
                )
            except Exception:
                pass
            return

        # Streaming session updates
        if msg.get("method") == "session/update":
            params = msg.get("params", {})
            upd = params.get("update", {}) if isinstance(params, dict) else {}
            if isinstance(upd, dict):
                self._handle_update(upd)

    def _read_loop(self, proc: Optional[subprocess.Popen[bytes]] = None) -> None:
        target = proc if proc is not None else self._proc
        if target is None or target.stdout is None:
            return
        try:
            for raw in target.stdout:
                line = raw.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                try:
                    self._handle_message(msg)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    sys.stderr.flush()
        finally:
            with self._lock:
                is_current = self._proc is target
            if is_current:
                self._ready = False
                self._starting = False
                self._fail_all_pending("ACP bağlantısı kapandı")
                if not self._closing:
                    rc = target.poll()
                    if rc is not None:
                        sys.stderr.write(f"[fieldcraft-ai-panel] agy acp exited rc={rc}\n")
                        sys.stderr.flush()
                    self._emit("status", state="error", text="ACP bağlantısı kapandı")

    def _handle_update(self, upd: dict[str, Any]) -> None:
        su = upd.get("sessionUpdate")
        if su == "agent_message_chunk":
            content = upd.get("content", {})
            txt = content.get("text", "") if isinstance(content, dict) else ""
            if txt:
                self._emit("chunk", text=txt)
        elif su == "agent_thought_chunk":
            self._emit("thinking")
        elif su in ("tool_call", "tool_call_update"):
            title = upd.get("title") or upd.get("name") or ""
            self._emit(
                "tool",
                tool_id=str(upd.get("toolCallId", "")),
                title=str(title),
                status=str(upd.get("status", "in_progress")),
                tool_kind=str(upd.get("kind", "")),
            )

    def _init_session_worker(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            init = self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "fieldcraft-remote-ai", "version": "1.1.0"},
                    "clientCapabilities": {},
                },
                timeout=25.0,
            )
            if self._proc is not proc:
                return
            if "error" in init:
                self._emit("status", state="error", text=f"Init hatası: {init['error']}")
                return
            self._create_session()
        except Exception as exc:
            if self._proc is proc:
                self._emit("status", state="error", text=f"Başlatma hatası: {exc}")
        finally:
            with self._lock:
                if self._proc is proc:
                    self._starting = False

    def _create_session(self) -> None:
        # Global ~/.gemini/config/mcp_config.json registers live `fieldcraft` ->
        # /usr/local/bin/fieldcraft-cli mcp --connect 127.0.0.1:7070 inside the container.
        # In addition, attach headless `solidcraft` CAD MCP when /usr/local/bin/solidcraft-cli
        # is mounted so users can ask the AI to draw + simulate brand-new 3D parts in one shot.
        sess = self._request(
            "session/new",
            {
                "cwd": _choose_cwd(),
                "mcpServers": build_session_mcp_servers(),
                "_meta": {
                    "antigravity": {
                        "systemPrompt": {"append": SYSTEM_PROMPT_APPEND},
                    }
                },
            },
            timeout=45.0,
        )
        if "error" in sess or "result" not in sess:
            self._emit("status", state="error", text=f"Oturum hatası: {sess.get('error')}")
            return
        res = sess["result"]
        self._session_id = str(res["sessionId"])
        models_obj = res.get("models") or {}
        avail = models_obj.get("availableModels") or []
        self._models = [
            {"id": str(m["modelId"]), "name": str(m.get("name") or m["modelId"])}
            for m in avail
            if isinstance(m, dict) and m.get("modelId")
        ]
        self._current_model_id = str(models_obj.get("currentModelId") or "")
        self._ready = True
        self._emit(
            "ready",
            session_id=self._session_id,
            models=self._models,
            current_model_id=self._current_model_id,
        )

    def new_session(self) -> None:
        def _worker() -> None:
            if not self.is_ready:
                self.start()
                return
            self._emit("status", state="busy", text="Yeni oturum açılıyor…")
            try:
                self._create_session()
            except Exception as exc:
                self._emit("status", state="error", text=f"Yeni oturum hatası: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def set_model(self, model_id: str) -> None:
        if not self.is_ready or not self._session_id or not model_id:
            return
        if model_id == self._current_model_id:
            return

        def _worker() -> None:
            try:
                r = self._request(
                    "session/set_model",
                    {"sessionId": self._session_id, "modelId": model_id},
                    timeout=15.0,
                )
                if "error" not in r:
                    self._current_model_id = model_id
                    self._emit("status", state="ready", text="Hazır • Canlı MCP")
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def send_prompt(self, text: str) -> None:
        def _worker() -> None:
            if not self.is_ready:
                if not self._starting:
                    self.start()
                deadline = time.monotonic() + 45.0
                while time.monotonic() < deadline and not self.is_ready:
                    if not self._starting and (self._proc is None or self._proc.poll() is not None):
                        break
                    time.sleep(0.15)
            if not self.is_ready or not self._session_id:
                self._emit("turn_done", error="AGY ACP bağlantısı hazır değil.")
                return
            try:
                resp = self._request(
                    "session/prompt",
                    {
                        "sessionId": self._session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                    timeout=900.0,
                )
                if "error" in resp:
                    self._emit("turn_done", error=str(resp["error"]))
                else:
                    stop_reason = resp.get("result", {}).get("stopReason", "end_turn")
                    self._emit("turn_done", stop_reason=stop_reason)
            except Exception as exc:
                self._emit("turn_done", error=str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def cancel(self) -> None:
        _cancel_fieldcraft_job()
        if not self.is_ready or not self._session_id:
            return
        try:
            self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self._session_id},
                }
            )
        except Exception:
            pass

    def stop(self) -> None:
        self._closing = True
        self._ready = False
        self._starting = False
        self._fail_all_pending("ACP oturumu kapatıldı")
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def run_gui() -> int:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GLib, Gtk, Pango  # type: ignore

    css = b"""
    window.fc-pill-win {
        background-color: #1E232B;
    }
    button.fc-pill-btn {
        background-image: none;
        box-shadow: none;
        text-shadow: none;
        background-color: #1E3B39;
        color: #E8FBF8;
        border: 1px solid #38C6B0;
        border-radius: 13px;
        padding: 2px 10px;
        font-size: 11.5px;
        font-weight: 700;
        min-height: 22px;
    }
    button.fc-pill-btn:hover {
        background-color: #28524F;
        border-color: #5CE4CF;
        color: #FFFFFF;
    }
    window.fc-sidebar {
        background-color: #1C2026;
        color: #E6EDF3;
    }
    box.fc-root {
        background-color: #1C2026;
        border-left: 1px solid #323A46;
    }
    box.fc-header {
        background-color: #22272F;
        border-bottom: 1px solid #2F3743;
        padding: 8px 10px;
    }
    box.fc-subbar {
        background-color: #1F242B;
        border-bottom: 1px solid #2A313C;
        padding: 5px 10px;
    }
    label.fc-title {
        color: #F0F6FC;
        font-weight: 700;
        font-size: 13px;
    }
    label.fc-spark {
        color: #38C6B0;
        font-weight: 700;
        font-size: 14px;
    }
    label.fc-status-ready {
        color: #38C6B0;
        font-size: 11px;
        font-weight: 600;
    }
    label.fc-status-busy {
        color: #E3B341;
        font-size: 11px;
        font-weight: 600;
    }
    label.fc-status-error {
        color: #F87171;
        font-size: 11px;
        font-weight: 600;
    }
    label.fc-mcp-tag {
        color: #8B949E;
        font-size: 10.5px;
    }
    button.fc-ghost-btn {
        background-image: none;
        box-shadow: none;
        text-shadow: none;
        background-color: #2A313C;
        color: #D8E1EB;
        border: 1px solid #3A4352;
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 11px;
        min-height: 22px;
    }
    button.fc-ghost-btn:hover {
        background-color: #343D4B;
        color: #FFFFFF;
    }
    box.fc-msg-user {
        background-color: #1A3331;
        border: 1px solid #2B5954;
        border-radius: 10px;
        padding: 8px 11px;
    }
    box.fc-msg-assistant {
        background-color: #242A33;
        border: 1px solid #313A47;
        border-radius: 10px;
        padding: 8px 11px;
    }
    box.fc-msg-error {
        background-color: #362024;
        border: 1px solid #6E333B;
        border-radius: 10px;
        padding: 8px 11px;
    }
    label.fc-msg-text {
        color: #E6EDF3;
        font-size: 12.5px;
    }
    label.fc-msg-role {
        color: #8B949E;
        font-size: 10.5px;
        font-weight: 600;
    }
    box.fc-tool-pill {
        background-color: #171B21;
        border: 1px solid #2C3440;
        border-radius: 7px;
        padding: 4px 8px;
    }
    label.fc-tool-text {
        color: #A5B4C4;
        font-family: monospace;
        font-size: 11px;
    }
    button.fc-starter {
        background-image: none;
        box-shadow: none;
        text-shadow: none;
        background-color: #222831;
        color: #D0DBE6;
        border: 1px solid #313B49;
        border-radius: 8px;
        padding: 7px 10px;
        font-size: 11.5px;
    }
    button.fc-starter:hover {
        background-color: #2A3440;
        border-color: #38C6B0;
        color: #FFFFFF;
    }
    box.fc-composer {
        background-color: #22272F;
        border-top: 1px solid #2F3743;
        padding: 8px 10px;
    }
    scrolledwindow.fc-input-wrap {
        background-color: #15191E;
        border: 1px solid #343D4B;
        border-radius: 8px;
    }
    scrolledwindow.fc-input-wrap:focus-within {
        border-color: #38C6B0;
    }
    textview.fc-input, textview.fc-input text {
        background-color: #15191E;
        color: #E6EDF3;
        font-size: 12.5px;
    }
    button.fc-send-btn {
        background-image: none;
        box-shadow: none;
        text-shadow: none;
        background-color: #38C6B0;
        color: #0D1C1A;
        border: 1px solid #38C6B0;
        border-radius: 8px;
        padding: 6px 14px;
        font-weight: 700;
        font-size: 12px;
    }
    button.fc-send-btn:hover {
        background-color: #4AD7C1;
        border-color: #4AD7C1;
    }
    button.fc-stop-btn {
        background-image: none;
        box-shadow: none;
        text-shadow: none;
        background-color: #D94B4B;
        color: #FFFFFF;
        border: 1px solid #D94B4B;
        border-radius: 8px;
        padding: 6px 14px;
        font-weight: 700;
        font-size: 12px;
    }
    button.fc-stop-btn:hover {
        background-color: #E85E5E;
    }
    label.fc-hint {
        color: #7D8590;
        font-size: 10.5px;
    }
    """

    provider = Gtk.CssProvider()
    provider.load_from_data(css)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )

    class FieldCraftAIPanelApp:
        def __init__(self) -> None:
            self.is_open = False
            self.is_generating = False
            self.acp_started = False
            self.model_ids: list[str] = []
            self.suppress_model_signal = False
            self.current_assistant_label: Optional[Gtk.Label] = None
            self.current_assistant_text: str = ""
            self.tool_widgets: dict[str, Gtk.Label] = {}
            self.tool_titles: dict[str, str] = {}
            self.empty_box: Optional[Gtk.Box] = None

            self.acp = AcpClient(on_event=lambda ev: GLib.idle_add(self._handle_acp_event, ev))
            self._build_pill_window()
            self._build_sidebar_window()
            write_panel_state(False, 0)
            self.pill_win.show_all()

        def _position_pill(self, *_args: Any) -> None:
            screen = Gdk.Screen.get_default()
            if screen is None:
                return
            w = screen.get_width()
            h = screen.get_height()
            x = max(8, w - PILL_WIDTH - 10)
            y = max(4, h - PILL_HEIGHT - 4)
            self.pill_win.move(x, y)

        def _build_pill_window(self) -> None:
            # POPUP (override_redirect) guarantees the compact pill stays visible above
            # full-viewport OpenGL FieldCraft without stealing keyboard focus.
            win = Gtk.Window(type=Gtk.WindowType.POPUP)
            win.set_wmclass("fieldcraft-ai-toggle", "fieldcraft-ai-toggle")
            win.set_role("fieldcraft-ai-toggle")
            win.set_title("FieldCraft AI Toggle")
            win.set_decorated(False)
            win.set_resizable(False)
            win.set_accept_focus(False)
            win.set_default_size(PILL_WIDTH, PILL_HEIGHT)
            win.get_style_context().add_class("fc-pill-win")

            btn = Gtk.Button(label="✦ AI Asistan")
            btn.set_tooltip_text("FieldCraft AI Asistanını Aç (Ctrl+Shift+A)")
            btn.get_style_context().add_class("fc-pill-btn")
            btn.connect("clicked", lambda _b: self.set_open(True))
            win.add(btn)
            self.pill_win = win
            self._position_pill()
            screen = Gdk.Screen.get_default()
            if screen is not None:
                screen.connect("size-changed", self._position_pill)

        def _build_sidebar_window(self) -> None:
            win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
            win.set_wmclass("fieldcraft-ai-panel", "fieldcraft-ai-panel")
            win.set_title("FieldCraft AI")
            win.set_decorated(False)
            win.set_skip_taskbar_hint(True)
            win.set_skip_pager_hint(True)
            win.set_default_size(DEFAULT_SIDEBAR_WIDTH, 710)
            win.get_style_context().add_class("fc-sidebar")
            win.connect("delete-event", lambda _w, _e: (self.set_open(False), True)[1])

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            root.get_style_context().add_class("fc-root")
            win.add(root)

            # Header
            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hdr.get_style_context().add_class("fc-header")
            spark = Gtk.Label(label="✦")
            spark.get_style_context().add_class("fc-spark")
            title = Gtk.Label(label="FieldCraft AI")
            title.get_style_context().add_class("fc-title")
            self.status_lbl = Gtk.Label(label="● Hazır")
            self.status_lbl.get_style_context().add_class("fc-status-ready")
            self.status_lbl.set_ellipsize(Pango.EllipsizeMode.END)

            new_btn = Gtk.Button(label="+ Yeni")
            new_btn.set_tooltip_text("Yeni sohbet oturumu başlat")
            new_btn.get_style_context().add_class("fc-ghost-btn")
            new_btn.connect("clicked", lambda _b: self._reset_chat())

            close_btn = Gtk.Button(label="✕")
            close_btn.set_tooltip_text("AI panelini gizle (Ctrl+Shift+A)")
            close_btn.get_style_context().add_class("fc-ghost-btn")
            close_btn.connect("clicked", lambda _b: self.set_open(False))

            hdr.pack_start(spark, False, False, 0)
            hdr.pack_start(title, False, False, 0)
            hdr.pack_start(self.status_lbl, True, True, 4)
            hdr.pack_end(close_btn, False, False, 0)
            hdr.pack_end(new_btn, False, False, 0)
            root.pack_start(hdr, False, False, 0)

            # Model selector + live MCP badge
            sub = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            sub.get_style_context().add_class("fc-subbar")
            self.model_combo = Gtk.ComboBoxText()
            self.model_combo.append_text("Gemini AGY Kasa (bağlanıyor…)")
            self.model_combo.set_active(0)
            self.model_combo.connect("changed", self._on_model_changed)
            mcp_badge = "MCP • CAD + CAE" if build_session_mcp_servers() else "MCP • Canlı"
            mcp_lbl = Gtk.Label(label=mcp_badge)
            mcp_lbl.get_style_context().add_class("fc-mcp-tag")
            sub.pack_start(self.model_combo, True, True, 0)
            sub.pack_end(mcp_lbl, False, False, 0)
            root.pack_start(sub, False, False, 0)

            # Message stream
            self.scroll = Gtk.ScrolledWindow()
            self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.msg_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.msg_list.set_margin_top(10)
            self.msg_list.set_margin_bottom(10)
            self.msg_list.set_margin_start(10)
            self.msg_list.set_margin_end(10)
            self.scroll.add(self.msg_list)
            root.pack_start(self.scroll, True, True, 0)
            self._show_empty_state()

            # Composer
            comp = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            comp.get_style_context().add_class("fc-composer")

            input_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            inp_scroll = Gtk.ScrolledWindow()
            inp_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            inp_scroll.set_size_request(-1, 64)
            inp_scroll.get_style_context().add_class("fc-input-wrap")

            self.input_view = Gtk.TextView()
            self.input_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.input_view.set_left_margin(8)
            self.input_view.set_right_margin(8)
            self.input_view.set_top_margin(6)
            self.input_view.set_bottom_margin(6)
            self.input_view.get_style_context().add_class("fc-input")
            self.input_view.connect("key-press-event", self._on_input_key)
            inp_scroll.add(self.input_view)

            self.action_btn = Gtk.Button(label="Gönder")
            self.action_btn.get_style_context().add_class("fc-send-btn")
            self.action_btn.set_valign(Gtk.Align.END)
            self.action_btn.connect("clicked", self._on_action_clicked)

            input_row.pack_start(inp_scroll, True, True, 0)
            input_row.pack_end(self.action_btn, False, False, 0)
            comp.pack_start(input_row, False, False, 0)

            hint = Gtk.Label(label="Enter: Gönder • Shift+Enter: Yeni satır • Ctrl+Shift+A: Gizle")
            hint.set_xalign(0.0)
            hint.get_style_context().add_class("fc-hint")
            comp.pack_start(hint, False, False, 0)
            root.pack_end(comp, False, False, 0)

            self.sidebar_win = win

        def _show_empty_state(self) -> None:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.set_margin_top(16)
            intro_text = (
                "FieldCraft (canlı CAE) + SolidCraft (CAD) bağlı.\n"
                "Sıfırdan 3D parça çizer, ekranda açar, mesh,\n"
                "malzeme, yük, çözüm ve sonuçları oluşturur."
                if build_session_mcp_servers()
                else (
                    "FieldCraft penceresine canlı MCP ile bağlı.\n"
                    "Mesh, malzeme, yük, sınır koşulu, çözüm ve\n"
                    "sonuçları doğrudan ekranda oluşturur."
                )
            )
            intro = Gtk.Label(label=intro_text)
            intro.set_line_wrap(True)
            intro.set_xalign(0.0)
            intro.get_style_context().add_class("fc-msg-text")
            box.pack_start(intro, False, False, 4)

            for title, prompt in STARTER_PROMPTS:
                b = Gtk.Button(label=f"→  {title}")
                b.set_halign(Gtk.Align.FILL)
                b.get_child().set_xalign(0.0)  # type: ignore[union-attr]
                b.get_style_context().add_class("fc-starter")
                b.connect("clicked", lambda _btn, p=prompt: self._submit_prompt(p))
                box.pack_start(b, False, False, 0)

            self.empty_box = box
            self.msg_list.pack_start(box, False, False, 0)
            self.msg_list.show_all()

        def _clear_empty_state(self) -> None:
            if self.empty_box is not None:
                self.msg_list.remove(self.empty_box)
                self.empty_box = None

        def _set_status(self, state: str, text: str) -> None:
            ctx = self.status_lbl.get_style_context()
            for c in ("fc-status-ready", "fc-status-busy", "fc-status-error"):
                ctx.remove_class(c)
            ctx.add_class(f"fc-status-{state}")
            prefix = {"ready": "● ", "busy": "◐ ", "error": "▲ "}.get(state, "● ")
            self.status_lbl.set_text(prefix + text)

        def _scroll_bottom(self) -> bool:
            adj = self.scroll.get_vadjustment()
            adj.set_value(adj.get_upper() - adj.get_page_size())
            return False

        def _append_bubble(self, role: str, text: str, css_class: str) -> Gtk.Label:
            self._clear_empty_state()
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            card.get_style_context().add_class(css_class)

            role_lbl = Gtk.Label(label=role)
            role_lbl.set_xalign(0.0)
            role_lbl.get_style_context().add_class("fc-msg-role")

            body_lbl = Gtk.Label(label=text)
            body_lbl.set_line_wrap(True)
            body_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            body_lbl.set_selectable(True)
            body_lbl.set_xalign(0.0)
            body_lbl.get_style_context().add_class("fc-msg-text")

            card.pack_start(role_lbl, False, False, 0)
            card.pack_start(body_lbl, False, False, 0)
            self.msg_list.pack_start(card, False, False, 0)
            self.msg_list.show_all()
            GLib.idle_add(self._scroll_bottom)
            return body_lbl

        def _update_tool_pill(self, tool_id: str, title: str, status: str) -> None:
            self._clear_empty_state()
            key = tool_id or title or "mcp"
            resolved_title = title.strip() or self.tool_titles.get(key) or "Araç"
            self.tool_titles[key] = resolved_title
            icon = "✓" if status == "completed" else ("✗" if status in ("failed", "error") else "⏳")
            label_text = f"{icon}  {resolved_title}"
            if key in self.tool_widgets:
                self.tool_widgets[key].set_text(label_text)
            else:
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                box.get_style_context().add_class("fc-tool-pill")
                lbl = Gtk.Label(label=label_text)
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.get_style_context().add_class("fc-tool-text")
                box.pack_start(lbl, True, True, 0)
                self.msg_list.pack_start(box, False, False, 0)
                self.msg_list.show_all()
                self.tool_widgets[key] = lbl
            GLib.idle_add(self._scroll_bottom)

        def _set_generating(self, active: bool) -> None:
            self.is_generating = active
            ctx = self.action_btn.get_style_context()
            if active:
                ctx.remove_class("fc-send-btn")
                ctx.add_class("fc-stop-btn")
                self.action_btn.set_label("Durdur")
                self._set_status("busy", "Çalışıyor…")
            else:
                ctx.remove_class("fc-stop-btn")
                ctx.add_class("fc-send-btn")
                self.action_btn.set_label("Gönder")
                if self.acp.is_ready:
                    self._set_status("ready", "Hazır")

        def _on_model_changed(self, combo: Gtk.ComboBoxText) -> None:
            if self.suppress_model_signal:
                return
            idx = combo.get_active()
            if 0 <= idx < len(self.model_ids):
                self.acp.set_model(self.model_ids[idx])

        def _on_input_key(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
            if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
                if not shift:
                    self._on_action_clicked(None)
                    return True
            return False

        def _on_action_clicked(self, _btn: Optional[Gtk.Button]) -> None:
            if self.is_generating:
                self.acp.cancel()
                self._set_status("busy", "Durduruluyor…")
                return
            buf = self.input_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
            if not text:
                return
            buf.set_text("")
            self._submit_prompt(text)

        def _submit_prompt(self, text: str) -> None:
            if self.is_generating:
                return
            self._append_bubble("Sen", text, "fc-msg-user")
            self.current_assistant_label = None
            self.current_assistant_text = ""
            self.tool_widgets.clear()
            self.tool_titles.clear()
            self._set_generating(True)
            self.acp.send_prompt(text)

        def _reset_chat(self) -> None:
            if self.is_generating:
                self.acp.cancel()
                self._set_generating(False)
            for child in list(self.msg_list.get_children()):
                self.msg_list.remove(child)
            self.current_assistant_label = None
            self.current_assistant_text = ""
            self.tool_widgets.clear()
            self.tool_titles.clear()
            self._show_empty_state()
            self.acp.new_session()

        def _handle_acp_event(self, ev: dict[str, Any]) -> bool:
            etype = ev.get("type")
            if etype == "status":
                self._set_status(str(ev.get("state", "busy")), str(ev.get("text", "")))
            elif etype == "ready":
                models = ev.get("models") or []
                cur_id = str(ev.get("current_model_id") or "")
                self.suppress_model_signal = True
                self.model_combo.remove_all()
                self.model_ids = []
                active_idx = 0
                for idx, m in enumerate(models):
                    self.model_ids.append(m["id"])
                    self.model_combo.append_text(m["name"])
                    if m["id"] == cur_id:
                        active_idx = idx
                if self.model_ids:
                    self.model_combo.set_active(active_idx)
                self.suppress_model_signal = False
                if not self.is_generating:
                    self._set_status("ready", "Hazır")
            elif etype == "thinking":
                if self.is_generating:
                    self._set_status("busy", "Düşünüyor…")
            elif etype == "tool":
                self._update_tool_pill(
                    str(ev.get("tool_id", "")),
                    str(ev.get("title", "MCP")),
                    str(ev.get("status", "in_progress")),
                )
            elif etype == "chunk":
                chunk = str(ev.get("text", ""))
                if not chunk:
                    return False
                if self.current_assistant_label is None:
                    self.current_assistant_text = chunk
                    self.current_assistant_label = self._append_bubble(
                        "FieldCraft AI", self.current_assistant_text, "fc-msg-assistant"
                    )
                else:
                    self.current_assistant_text += chunk
                    self.current_assistant_label.set_text(self.current_assistant_text)
                    GLib.idle_add(self._scroll_bottom)
            elif etype == "turn_done":
                err = ev.get("error")
                if err:
                    self._append_bubble("Hata", str(err), "fc-msg-error")
                self.current_assistant_label = None
                self.current_assistant_text = ""
                self._set_generating(False)
            return False

        def set_open(self, open_panel: bool) -> None:
            if open_panel == self.is_open:
                return
            self.is_open = open_panel
            if open_panel:
                self.pill_win.hide()
                self.sidebar_win.show_all()
                write_panel_state(True, DEFAULT_SIDEBAR_WIDTH)
                if not self.acp_started:
                    self.acp_started = True
                    self.acp.start()
                GLib.timeout_add(120, lambda: (self.input_view.grab_focus(), False)[1])
            else:
                self.sidebar_win.hide()
                self._position_pill()
                self.pill_win.show_all()
                write_panel_state(False, 0)

        def toggle(self) -> bool:
            self.set_open(not self.is_open)
            return False

        def shutdown(self) -> None:
            write_panel_state(False, 0)
            self.acp.stop()
            Gtk.main_quit()

    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")

    app = FieldCraftAIPanelApp()

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, app.toggle)
    GLib.unix_signal_add(
        GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: (app.shutdown(), False)[1]
    )
    GLib.unix_signal_add(
        GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: (app.shutdown(), False)[1]
    )

    try:
        Gtk.main()
    finally:
        app.acp.stop()
        try:
            PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--toggle":
        if PID_FILE.exists():
            try:
                pid = int(PID_FILE.read_text(encoding="utf-8").strip())
                os.kill(pid, signal.SIGUSR2)
                return 0
            except Exception:
                return 1
        return 1
    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
