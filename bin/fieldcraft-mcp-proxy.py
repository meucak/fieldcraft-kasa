#!/usr/bin/env python3
"""
fieldcraft-mcp-proxy: Lightweight stdio JSON-RPC 2.0 proxy for `fieldcraft-cli mcp`.

Fixes an upstream FieldCraft v0.8.1 JSON Schema omission where nested coordinate
arrays (`probe.at` and `probe.points`) omit their inner `"items"` schema, which
causes Gemini / Antigravity (`agy`) API to reject the tool declarations with
HTTP 400 INVALID_ARGUMENT (`items.items: missing field`).

All other JSON-RPC messages are forwarded unmodified with zero buffering delay.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from typing import Any


def sanitize_schema(node: Any) -> Any:
    """Recursively ensure every JSON Schema array node declares `items` for Gemini API compatibility."""
    if isinstance(node, list):
        return [sanitize_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: sanitize_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "additionalProperties") and isinstance(v, dict):
            out[k] = sanitize_schema(v)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[k] = [sanitize_schema(sub) for sub in v]
        else:
            out[k] = v

    if out.get("type") == "array" and "items" not in out:
        # FieldCraft's inner arrays lacking `items` are 3D coordinate triples [x, y, z]
        out["items"] = {"type": "number"}

    return out


def rewrite_mcp_response_line(raw_line: bytes) -> bytes:
    """Sanitize `tools/list` responses while leaving all other MCP lines untouched."""
    if b'"inputSchema"' not in raw_line and b'"tools"' not in raw_line:
        return raw_line
    try:
        msg = json.loads(raw_line.decode("utf-8"))
    except Exception:
        return raw_line
    if not isinstance(msg, dict):
        return raw_line
    result = msg.get("result")
    if not isinstance(result, dict):
        return raw_line
    tools = result.get("tools")
    if not isinstance(tools, list):
        return raw_line

    changed = False
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("inputSchema"), dict):
            sanitized = sanitize_schema(tool["inputSchema"])
            if sanitized != tool["inputSchema"]:
                tool["inputSchema"] = sanitized
                changed = True

    if not changed:
        return raw_line
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: fieldcraft-mcp-proxy <fieldcraft-cli> [args...]\n")
        return 2

    cmd = sys.argv[1:]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _on_signal(signum: int, _frame: Any) -> None:
        try:
            proc.send_signal(signum)
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _pump_stdin() -> None:
        try:
            for line in sys.stdin.buffer:
                try:
                    proc.stdin.write(line)
                    proc.stdin.flush()
                except BrokenPipeError:
                    break
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    t_in = threading.Thread(target=_pump_stdin, daemon=True)
    t_in.start()

    try:
        for raw_line in proc.stdout:
            out = rewrite_mcp_response_line(raw_line)
            try:
                sys.stdout.buffer.write(out)
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                break
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except Exception:
                proc.kill()

    return int(proc.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
