#!/usr/bin/env bash
set -euo pipefail

export HOME=/home/kasa
export DISPLAY=:1
export XDG_DATA_HOME=/home/kasa/.local/share
export XDG_CONFIG_HOME=/home/kasa/.config
export XDG_CACHE_HOME=/home/kasa/.cache
export XDG_RUNTIME_DIR=/tmp/runtime-kasa
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
export XDG_CURRENT_DESKTOP=GNOME
export FIELDCRAFT_ON_KASA=1
export FIELDCRAFT_CONTROL_PORT="${FIELDCRAFT_CONTROL_PORT:-7070}"
export FIELDCRAFT_RECOVERY_DIR="${FIELDCRAFT_RECOVERY_DIR:-/home/kasa/.local/share/fieldcraft/recovery}"
export FIELDCRAFT_CRASH_DIR="${FIELDCRAFT_CRASH_DIR:-/home/kasa/.local/share/fieldcraft/crashes}"
export FIELDCRAFT_IDLE_SHUTDOWN_SEC="${FIELDCRAFT_IDLE_SHUTDOWN_SEC:-180}"
export WGPU_POWER_PREF=high

# Prefer hardware DRI3/OpenGL via Kasa GPU (/dev/dri/renderD128); gracefully fall back to llvmpipe if unavailable
RENDER_ARGS=()
if [ -r /dev/dri/renderD128 ] && [ "${LIBGL_ALWAYS_SOFTWARE:-0}" != "1" ]; then
  RENDER_ARGS=(-rendernode /dev/dri/renderD128)
  export WGPU_BACKEND="${WGPU_BACKEND:-gl}"
  unset LIBGL_ALWAYS_SOFTWARE
else
  export LIBGL_ALWAYS_SOFTWARE=1
fi
if [ -n "${MESA_LOADER_DRIVER_OVERRIDE:-}" ]; then
  export MESA_LOADER_DRIVER_OVERRIDE
else
  unset MESA_LOADER_DRIVER_OVERRIDE
fi

mkdir -p \
  /home/kasa/.vnc \
  /home/kasa/.local/share/fieldcraft \
  "${FIELDCRAFT_RECOVERY_DIR}" \
  "${FIELDCRAFT_CRASH_DIR}" \
  /home/kasa/.cache/fieldcraft \
  /tmp/fieldcraft-kasa \
  "${XDG_RUNTIME_DIR}"
chmod 700 "${XDG_RUNTIME_DIR}"

# Clean stale X locks & stale D-Bus socket from previous runs
rm -f /tmp/.X1-lock /tmp/.X11-unix/X1 "${XDG_RUNTIME_DIR}/bus"

# Start Xvnc bound inside container (host docker-compose publishes ONLY on 127.0.0.1:5902!)
# SecurityTypes=None is safe because ONLY SSH-authenticated loopback tunnels can reach 127.0.0.1:5902.
Xvnc :1 \
  -desktop "FieldCraft Remote [Kasa]" \
  -geometry 1366x710 \
  -depth 24 \
  -rfbport 5902 \
  -SecurityTypes None \
  -BlacklistThreshold=0 \
  -BlacklistTimeout=0 \
  -AlwaysShared=1 \
  -AcceptSetDesktopSize=1 \
  -DisconnectClients=0 \
  -NeverShared=0 \
  -CompareFB=2 \
  -FrameRate=30 \
  "${RENDER_ARGS[@]}" \
  >/tmp/fieldcraft-kasa/xvnc.log 2>&1 &
XVNC_PID=$!

# Wait for X server readiness
for _ in $(seq 1 50); do
  if xdpyinfo -display :1 >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

# Set a dark neutral root background instead of stark dead black
xsetroot -solid "#181a20" >/dev/null 2>&1 || true

# Start session D-Bus daemon so xdg-desktop-portal FileChooser works natively inside Docker
dbus-daemon --session --address="$DBUS_SESSION_BUS_ADDRESS" --nofork --nopidfile >/tmp/fieldcraft-kasa/dbus.log 2>&1 &
DBUS_PID=$!
for _ in $(seq 1 30); do
  if [ -S "${XDG_RUNTIME_DIR}/bus" ]; then
    break
  fi
  sleep 0.1
done

# Start lightweight Openbox window manager (undecorated maximized FieldCraft + above-layer dialogs)
openbox --config-file /home/kasa/.config/openbox/rc.xml >/tmp/fieldcraft-kasa/openbox.log 2>&1 &
OPENBOX_PID=$!

# Start XDG Desktop Portal GTK backend and portal frontend for native Save/Open file dialogs
PORTAL_GTK_BIN=""
for cand in /usr/libexec/xdg-desktop-portal-gtk /usr/lib/xdg-desktop-portal/xdg-desktop-portal-gtk /usr/lib/xdg-desktop-portal-gtk; do
  if [ -x "$cand" ]; then
    PORTAL_GTK_BIN="$cand"
    break
  fi
done
PORTAL_GTK_PID=""
if [ -n "$PORTAL_GTK_BIN" ]; then
  "$PORTAL_GTK_BIN" >/tmp/fieldcraft-kasa/portal-gtk.log 2>&1 &
  PORTAL_GTK_PID=$!
  sleep 0.4
fi

PORTAL_BIN=""
for cand in /usr/libexec/xdg-desktop-portal /usr/lib/xdg-desktop-portal/xdg-desktop-portal; do
  if [ -x "$cand" ]; then
    PORTAL_BIN="$cand"
    break
  fi
done
PORTAL_PID=""
if [ -n "$PORTAL_BIN" ]; then
  "$PORTAL_BIN" --replace >/tmp/fieldcraft-kasa/portal.log 2>&1 &
  PORTAL_PID=$!
fi

# Start X11 Window Guardian + AI Tiler + Idle Auto-Shutdown Watchdog
/usr/local/bin/fieldcraft-window-guard >/tmp/fieldcraft-kasa/window-guard.log 2>&1 &
GUARD_PID=$!

# Start Docked AI Agent Sidebar (collapsed teal pill until clicked or Ctrl+Shift+A)
/usr/local/bin/fieldcraft-ai-panel >/tmp/fieldcraft-kasa/ai-panel.log 2>&1 &
AI_PANEL_PID=$!

CLEANED_UP=0
cleanup() {
  if [ "$CLEANED_UP" -eq 1 ]; then
    return
  fi
  CLEANED_UP=1
  /usr/local/bin/kasa-session-ctl stop --no-container-kill --no-save --reason container_stop >/dev/null 2>&1 || true
  kill "$AI_PANEL_PID" "$GUARD_PID" "$OPENBOX_PID" "$DBUS_PID" 2>/dev/null || true
  [ -n "$PORTAL_PID" ] && kill "$PORTAL_PID" 2>/dev/null || true
  [ -n "$PORTAL_GTK_PID" ] && kill "$PORTAL_GTK_PID" 2>/dev/null || true
  kill "$XVNC_PID" 2>/dev/null || true
  for _ in $(seq 1 15); do
    if ! kill -0 "$XVNC_PID" 2>/dev/null; then
      break
    fi
    sleep 0.1
  done
  kill -9 "$XVNC_PID" 2>/dev/null || true
  exit 0
}
trap cleanup TERM INT

wait "$XVNC_PID" || true
cleanup
