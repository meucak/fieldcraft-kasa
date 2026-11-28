from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path("/home/kasa/apps/fieldcraft-kasa")
sys.path.insert(0, str(ROOT / "lib"))


def _load_script_module(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestFieldCraftControlAndEnv(unittest.TestCase):
    def test_control_rpc_round_trip(self):
        import kasa_session_ctl

        received = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def serve_one():
            conn, _ = srv.accept()
            with conn:
                line = conn.makefile("r", encoding="utf-8").readline()
                req = json.loads(line)
                received.append(req)
                reply = {"id": req["id"], "ok": True, "result": {"job": None}}
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

        t = threading.Thread(target=serve_one, daemon=True)
        t.start()

        res = kasa_session_ctl.control_call("job.status", port=port)
        self.assertTrue(res["ok"])
        self.assertEqual(received[0]["method"], "job.status")
        self.assertNotIn("token", received[0])
        srv.close()

    def test_build_render_env_sets_hardware_gl_portal_and_persistent_state(self):
        import kasa_session_ctl

        env = kasa_session_ctl.build_render_env(
            {"DISPLAY": ":1", "LIBGL_ALWAYS_SOFTWARE": "0"},
            rendernode_readable=True,
        )
        self.assertEqual(env["WGPU_BACKEND"], "gl")
        self.assertEqual(env["WGPU_POWER_PREF"], "high")
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/tmp/runtime-kasa")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/runtime-kasa/bus")
        self.assertEqual(env["XDG_CURRENT_DESKTOP"], "GNOME")
        self.assertEqual(env["FIELDCRAFT_RECOVERY_DIR"], "/home/kasa/.local/share/fieldcraft/recovery")
        self.assertEqual(env["FIELDCRAFT_CRASH_DIR"], "/home/kasa/.local/share/fieldcraft/crashes")
        self.assertNotIn("LIBGL_ALWAYS_SOFTWARE", env)

    def test_build_render_env_falls_back_to_software_when_no_rendernode(self):
        import kasa_session_ctl

        env = kasa_session_ctl.build_render_env(
            {"DISPLAY": ":1"},
            rendernode_readable=False,
        )
        self.assertEqual(env["LIBGL_ALWAYS_SOFTWARE"], "1")
        self.assertEqual(env["FIELDCRAFT_GPU"], "software")

    def test_open_command_for_path(self):
        import kasa_session_ctl

        self.assertEqual(kasa_session_ctl.open_command_for_path("/tmp/model.fieldcraft"), "file.open")
        self.assertEqual(kasa_session_ctl.open_command_for_path("/tmp/part.sc"), "geometry.open")
        self.assertEqual(kasa_session_ctl.open_command_for_path("/tmp/part.solidcraft"), "geometry.open")
        self.assertEqual(kasa_session_ctl.open_command_for_path("/tmp/part.step"), "geometry.open")
        self.assertEqual(kasa_session_ctl.open_command_for_path("/tmp/part.stl"), "geometry.open")

    def test_session_exit_sentinel_does_not_overwrite_first_reason(self):
        import kasa_session_ctl

        with tempfile.TemporaryDirectory() as td:
            sentinel = Path(td) / ".session_exit"
            self.assertTrue(
                kasa_session_ctl.write_session_exit(
                    "app_exited", returncode=0, overwrite=False, sentinel_path=sentinel
                )
            )
            self.assertFalse(
                kasa_session_ctl.write_session_exit(
                    "container_stop", overwrite=False, sentinel_path=sentinel
                )
            )
            data = json.loads(sentinel.read_text(encoding="utf-8"))
            self.assertEqual(data["reason"], "app_exited")
            self.assertEqual(data["returncode"], 0)
            kasa_session_ctl.clear_session_exit(sentinel_path=sentinel)
            self.assertFalse(sentinel.exists())


class TestFieldCraftWindowGuard(unittest.TestCase):
    def test_count_established_vnc_clients_parses_tcp_and_tcp6(self):
        guard = _load_script_module("_fc_guard", ROOT / "fieldcraft-window-guard.py")
        with tempfile.TemporaryDirectory() as td:
            tcp = Path(td) / "tcp"
            tcp6 = Path(td) / "tcp6"
            # Port 5902 = 0x170E; 0A = LISTEN, 01 = ESTABLISHED
            tcp.write_text(
                "  sl  local_address rem_address   st\n"
                "   0: 00000000:170E 00000000:0000 0A\n"
                "   1: 010011AC:170E 020011AC:C001 01\n",
                encoding="utf-8",
            )
            tcp6.write_text(
                "  sl  local_address rem_address   st\n"
                "   0: 0000000000000000FFFF0000010011AC:170E 0000000000000000FFFF0000020011AC:C002 01\n"
                "   1: 00000000000000000000000000000000:170E 00000000000000000000000000000000:0000 0A\n",
                encoding="utf-8",
            )
            self.assertEqual(guard.count_established_vnc_clients(5902, (tcp, tcp6)), 2)
            self.assertEqual(guard.count_established_vnc_clients(5901, (tcp, tcp6)), 0)


class TestFieldCraftRemoteSupervisor(unittest.TestCase):
    def test_classify_vnc_exit_clean_app_exit_vs_reconnect(self):
        mod = _load_script_module("_fieldcraft_remote", ROOT / "toshi-pkg" / "fieldcraft-remote")

        # User closed VNC window directly
        self.assertEqual(mod.classify_vnc_exit(0, True), "clean_exit")
        # User clicked FieldCraft's own X / Quit (Xvnc shut down cleanly -> rc=1)
        self.assertEqual(
            mod.classify_vnc_exit(
                1,
                True,
                {"container_running": False, "exit_info": {"reason": "app_exited", "ts": time.time()}},
            ),
            "clean_exit",
        )
        # Idle timeout shut down container cleanly
        self.assertEqual(
            mod.classify_vnc_exit(
                1,
                False,
                {"container_running": False, "exit_info": {"reason": "idle_timeout", "ts": time.time()}},
            ),
            "clean_exit",
        )
        # Genuine network drop (Kasa unreachable -> remote_exit_info=None)
        self.assertEqual(mod.classify_vnc_exit(1, True, None), "reconnect")
        self.assertEqual(mod.classify_vnc_exit(0, False, None), "reconnect")
        self.assertEqual(mod.classify_vnc_exit(None, False, None), "reconnect")
        self.assertEqual(mod.classify_vnc_exit(255, False, None), "reconnect")

    def test_build_ssh_and_vnc_cmds(self):
        mod = _load_script_module("_fieldcraft_remote", ROOT / "toshi-pkg" / "fieldcraft-remote")

        ssh_cmd = mod.build_ssh_tunnel_cmd(59999, "kasa-ts")
        joined_ssh = " ".join(ssh_cmd)
        self.assertIn("ExitOnForwardFailure=yes", joined_ssh)
        self.assertIn("Compression=no", joined_ssh)
        self.assertIn("aes128-gcm@openssh.com", joined_ssh)
        self.assertIn("127.0.0.1:59999:127.0.0.1:5902", joined_ssh)
        self.assertIn("kasa-ts", ssh_cmd)

        vnc_cmd = mod.build_vncviewer_cmd(59999)
        self.assertNotIn("-name", vnc_cmd)
        self.assertIn("-ReconnectOnError=0", vnc_cmd)
        self.assertIn("-AlertOnFatalError=0", vnc_cmd)
        self.assertIn("-PreferredEncoding=Tight", vnc_cmd)
        self.assertIn("127.0.0.1::59999", vnc_cmd)

    def test_is_local_port_listening_passive_check(self):
        mod = _load_script_module("_fieldcraft_remote", ROOT / "toshi-pkg" / "fieldcraft-remote")

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.bind(("127.0.0.1", 0))
            port = srv.getsockname()[1]
            srv.listen(1)
            self.assertTrue(mod.is_local_port_listening(port))

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
            s2.bind(("127.0.0.1", 0))
            unused_port = s2.getsockname()[1]
        self.assertFalse(mod.is_local_port_listening(unused_port))


class TestInfraAndZeroBackgroundConfig(unittest.TestCase):
    def test_infra_files_parity_and_on_demand_shutdown(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('restart: "no"', compose)
        self.assertNotIn("unless-stopped", compose)
        self.assertIn("127.0.0.1:5902:5902", compose)
        self.assertIn("/dev/dri:/dev/dri", compose)
        self.assertNotIn("LIBGL_ALWAYS_SOFTWARE=1", compose)
        self.assertIn("WGPU_BACKEND=gl", compose)
        self.assertIn("/home/kasa/mnt/toshi", compose)
        self.assertIn("propagation: rslave", compose)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/runtime-kasa/bus", compose)
        self.assertIn("FIELDCRAFT_RECOVERY_DIR=/home/kasa/.local/share/fieldcraft/recovery", compose)

        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("xdg-desktop-portal", dockerfile)
        self.assertIn("xdg-desktop-portal-gtk", dockerfile)
        self.assertIn("dbus-x11", dockerfile)
        self.assertIn("/mnt/toshi/3d", dockerfile)
        self.assertIn("/mnt/toshi/Desktop", dockerfile)
        self.assertIn("EXPOSE 5902", dockerfile)

        entrypoint = (ROOT / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("-rendernode /dev/dri/renderD128", entrypoint)
        self.assertIn("-rfbport 5902", entrypoint)
        self.assertIn("-CompareFB=2", entrypoint)
        self.assertIn("-BlacklistThreshold=0", entrypoint)
        self.assertIn("-BlacklistTimeout=0", entrypoint)
        self.assertIn("unset MESA_LOADER_DRIVER_OVERRIDE", entrypoint)
        self.assertIn("dbus-daemon --session", entrypoint)
        self.assertIn("xdg-desktop-portal-gtk", entrypoint)
        self.assertIn("xdg-desktop-portal", entrypoint)
        self.assertIn("fieldcraft-window-guard", entrypoint)
        self.assertIn("xsetroot", entrypoint)

        openbox_rc = (ROOT / "openbox-rc.xml").read_text(encoding="utf-8")
        self.assertIn('class="io.github.tangencylabs.fieldcraft"', openbox_rc)
        self.assertIn('class="Xdg-desktop-portal-gtk"', openbox_rc)
        self.assertIn('type="dialog"', openbox_rc)
        self.assertIn("<layer>above</layer>", openbox_rc)

        guard_py = (ROOT / "fieldcraft-window-guard.py").read_text(encoding="utf-8")
        self.assertIn("find_dialog_wids", guard_py)
        self.assertIn("count_established_vnc_clients", guard_py)
        self.assertIn("idle_shutdown_worker", guard_py)

        desktop = (ROOT / "toshi-pkg" / "fieldcraft-remote.desktop").read_text(encoding="utf-8")
        self.assertIn("StartupWMClass=TigerVNC Viewer", desktop)
        self.assertIn("Exec=/home/toshi/.local/bin/fieldcraft-remote %F", desktop)

        self.assertIn("/home/kasa/.local/bin/agy:/home/kasa/.local/bin/agy:ro", compose)
        self.assertIn("/home/kasa/.gemini:/home/kasa/.gemini:rw", compose)
        self.assertIn("solidcraft-cli:/usr/local/bin/solidcraft-cli:ro", compose)
        self.assertIn("fieldcraft-ai-panel", dockerfile)
        self.assertIn("fieldcraft-mcp-proxy", dockerfile)
        self.assertIn("fieldcraft-ai-panel", entrypoint)
        self.assertIn("C-S-a", openbox_rc)


class TestMcpProxyAndAiPanel(unittest.TestCase):
    def test_mcp_proxy_sanitizes_probe_nested_arrays_for_gemini(self):
        proxy = _load_script_module("_fc_mcp_proxy", ROOT / "bin" / "fieldcraft-mcp-proxy.py")

        raw = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "tools": [
                        {
                            "name": "probe",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "at": {"type": "array", "items": {"type": "array"}},
                                    "points": {"type": "array", "items": {"type": "array"}},
                                    "nodes": {"type": "array", "items": {"type": "integer"}},
                                },
                            },
                        }
                    ]
                },
            }
        ).encode("utf-8") + b"\n"

        rewritten = json.loads(proxy.rewrite_mcp_response_line(raw).decode("utf-8"))
        props = rewritten["result"]["tools"][0]["inputSchema"]["properties"]
        self.assertEqual(props["at"]["items"]["items"], {"type": "number"})
        self.assertEqual(props["points"]["items"]["items"], {"type": "number"})
        self.assertEqual(props["nodes"]["items"], {"type": "integer"})

    def test_tile_layout_respects_fieldcraft_min_width_and_pill_placement(self):
        guard = _load_script_module("_fc_guard_tile", ROOT / "fieldcraft-window-guard.py")

        # 1366x710 with AI sidebar open: FieldCraft >= 960px, sidebar 380px, zero overlap
        open_1366 = guard.compute_tile_layout(1366, 710, ai_open=True, requested_width=380)
        self.assertEqual(open_1366["fieldcraft"], (0, 0, 986, 710))
        self.assertEqual(open_1366["ai_panel"], (986, 0, 380, 710))

        # Tight 1300x710 clamps sidebar to 340 so FieldCraft keeps >= 960px
        open_1300 = guard.compute_tile_layout(1300, 710, ai_open=True, requested_width=380)
        self.assertEqual(open_1300["fieldcraft"], (0, 0, 960, 710))
        self.assertEqual(open_1300["ai_panel"], (960, 0, 340, 710))

        # Collapsed: FieldCraft takes 100% width, pill parks cleanly at bottom-right
        closed = guard.compute_tile_layout(1366, 710, ai_open=False)
        self.assertEqual(closed["fieldcraft"], (0, 0, 1366, 710))
        self.assertEqual(closed["ai_toggle"], (1244, 680, 112, 26))

    def test_ai_panel_permission_selector_prefers_allow_always(self):
        panel = _load_script_module("_fc_ai_panel", ROOT / "fieldcraft-ai-panel.py")
        opts = [
            {"optionId": "reject", "kind": "reject_once"},
            {"optionId": "opt_once", "kind": "allow_once"},
            {"optionId": "opt_always", "kind": "allow_always"},
        ]
        self.assertEqual(panel.select_permission_option_id(opts), "opt_always")

    def test_ai_panel_handles_tool_call_and_update_without_kind_collision(self):
        panel = _load_script_module("_fc_ai_panel_tool", ROOT / "fieldcraft-ai-panel.py")
        events: list[dict] = []
        acp = panel.AcpClient(on_event=events.append)

        acp._handle_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call_1",
                "name": "mcp_fieldcraft_inspect_model",
                "title": "Run mcp_fieldcraft_inspect_model",
                "status": "in_progress",
                "kind": "other",
            }
        )
        acp._handle_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call_1",
                "status": "completed",
                "kind": "other",
            }
        )

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "tool")
        self.assertEqual(events[0]["tool_id"], "call_1")
        self.assertEqual(events[0]["status"], "in_progress")
        self.assertEqual(events[1]["type"], "tool")
        self.assertEqual(events[1]["status"], "completed")

    def test_ai_panel_read_loop_processes_tools_and_unblocks_pending_on_eof(self):
        import io
        import queue

        panel = _load_script_module("_fc_ai_panel_loop", ROOT / "fieldcraft-ai-panel.py")
        events: list[dict] = []
        acp = panel.AcpClient(on_event=events.append)

        stream_lines = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-1",
                            "title": "Read skill",
                            "status": "in_progress",
                            "kind": "read",
                        }
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Merhaba"},
                        }
                    },
                }
            ),
        ]

        class _FakeProc:
            def __init__(self, lines):
                self.stdout = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
                self.stdin = io.BytesIO()

            def poll(self):
                return 0

        fake_proc = _FakeProc(stream_lines)
        acp._proc = fake_proc
        acp._ready = True
        pending_q: queue.Queue = queue.Queue(maxsize=1)
        acp._pending[42] = pending_q

        acp._read_loop(fake_proc)

        types = [e["type"] for e in events]
        self.assertIn("tool", types)
        self.assertIn("chunk", types)
        self.assertIn("status", types)
        self.assertFalse(acp._ready)
        # Pending request must be immediately unblocked on EOF instead of hanging for 900s
        reply = pending_q.get(timeout=0.5)
        self.assertIn("error", reply)

    def test_ai_panel_stale_read_loop_does_not_clobber_new_process(self):
        import io

        panel = _load_script_module("_fc_ai_panel_race", ROOT / "fieldcraft-ai-panel.py")
        events: list[dict] = []
        acp = panel.AcpClient(on_event=events.append)

        class _FakeProc:
            def __init__(self):
                self.stdout = io.BytesIO(b"")

            def poll(self):
                return None

        old_proc = _FakeProc()
        new_proc = _FakeProc()
        acp._proc = new_proc
        acp._ready = True

        acp._read_loop(old_proc)

        self.assertTrue(acp._ready)
        self.assertEqual(events, [])

    def test_ai_panel_session_mcp_servers_adds_solidcraft_when_executable(self):
        panel = _load_script_module("_fc_ai_panel_mcp", ROOT / "fieldcraft-ai-panel.py")
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "solidcraft-cli"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            servers = panel.build_session_mcp_servers(str(fake_bin))
            self.assertEqual(len(servers), 1)
            self.assertEqual(servers[0]["name"], "solidcraft")
            self.assertEqual(servers[0]["command"], str(fake_bin))
            self.assertIn("--headless", servers[0]["args"])
            self.assertIn("--allow-any-path", servers[0]["args"])

            self.assertEqual(panel.build_session_mcp_servers(str(Path(td) / "missing")), [])


if __name__ == "__main__":
    unittest.main()
