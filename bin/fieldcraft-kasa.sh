#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/home/kasa/apps/fieldcraft-kasa"
CTL="$APP_DIR/bin/fieldcraft-kasa-ctl"
CLI="$APP_DIR/bin/fieldcraft-cli-remote"
TOSHI_SSH="toshi@100.79.246.19"

open_on_toshi() {
    local file_arg="${1:-}"
    if ssh -o BatchMode=yes -o ConnectTimeout=3 "$TOSHI_SSH" \
        "export DISPLAY=:0 XAUTHORITY=/home/toshi/.Xauthority DBUS_SESSION_BUS_ADDRESS=\"unix:path=/run/user/\$(id -u)/bus\"; \
         nohup /home/toshi/.local/bin/fieldcraft-remote ${file_arg:+$(printf '%q' "$file_arg")} >/dev/null 2>&1 </dev/null &" 2>/dev/null; then
        echo "FieldCraft Remote Toshi masaüstünde açıldı (kapatıldığında Kasa konteyneri de otomatik kapanır)."
        return 0
    fi
    echo "Toshi masaüstüne ulaşılamadı. Konteyneri manuel yönetmek için:"
    echo "  fieldcraft start   # Kasa konteynerini başlat"
    echo "  fieldcraft stop    # FieldCraft ve konteyneri tamamen kapat"
    echo "  fieldcraft status  # Durum bilgisi"
    echo "  fieldcraft cli ... # Headless / MCP CLI çalıştır"
    return 1
}

case "${1:-}" in
    "" )
        open_on_toshi ""
        ;;
    start)
        shift
        exec "$CTL" start "$@"
        ;;
    stop)
        shift
        exec "$CTL" stop "$@"
        ;;
    status|--status)
        exec "$CTL" status
        ;;
    wakeup)
        exec "$CTL" wakeup
        ;;
    logs)
        if docker inspect -f '{{.State.Running}}' fieldcraft-kasa 2>/dev/null | grep -q true; then
            docker exec fieldcraft-kasa bash -c 'tail -n 60 /tmp/fieldcraft-kasa/fieldcraft.out /tmp/fieldcraft-kasa/window-guard.log /tmp/fieldcraft-kasa/xvnc.log 2>/dev/null'
        else
            echo "fieldcraft-kasa konteyneri şu anda kapalı (arka planda çalışmıyor)."
            "$CTL" status
        fi
        ;;
    cli)
        shift
        exec "$CLI" "$@"
        ;;
    mcp)
        exec "$CLI" "$@"
        ;;
    --version|-V)
        exec "$CLI" --version
        ;;
    -h|--help|help)
        cat <<'EOF'
FieldCraft Kasa Başlatıcı (`fieldcraft`)

Kullanım:
  fieldcraft [dosya]    Toshi masaüstünde FieldCraft Remote'u açar (kapatınca Kasa da kapanır)
  fieldcraft start      Kasa Docker konteynerini ve FieldCraft oturumunu başlatır
  fieldcraft stop       FieldCraft'ı güvenle kapatır ve Kasa konteynerini durdurur
  fieldcraft status     Konteyner ve oturum durumunu JSON olarak gösterir
  fieldcraft logs       Aktif oturum günlüklerini gösterir
  fieldcraft cli ...    fieldcraft-cli komutlarını çalıştırır
  fieldcraft mcp ...    FieldCraft MCP sunucusunu başlatır
EOF
        ;;
    *)
        open_on_toshi "$1"
        ;;
esac
