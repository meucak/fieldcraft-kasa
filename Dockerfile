FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    adwaita-icon-theme \
    ca-certificates \
    curl \
    dbus-x11 \
    fonts-dejavu-core \
    fonts-liberation \
    fonts-noto-core \
    libegl1 \
    libfontconfig1 \
    libfreetype6 \
    libgl1 \
    libgl1-mesa-dri \
    libglib2.0-bin \
    libglu1-mesa \
    libglx-mesa0 \
    libvulkan1 \
    libx11-6 \
    libx11-xcb1 \
    libxcb1 \
    libxcursor1 \
    libxext6 \
    libxfixes3 \
    libxi6 \
    libxkbcommon-x11-0 \
    libxkbcommon0 \
    libxrandr2 \
    libxrender1 \
    mesa-vulkan-drivers \
    openbox \
    procps \
    python3 \
    tigervnc-standalone-server \
    tigervnc-tools \
    x11-utils \
    x11-xserver-utils \
    xauth \
    xdg-desktop-portal \
    xdg-desktop-portal-gtk \
    xdotool \
    zenity \
    && rm -rf /var/lib/apt/lists/*

# Match Kasa host user UID/GID 1000 so bind-mounted state and SSHFS Toshi dirs have clean permissions
RUN groupadd -g 1000 kasa && \
    useradd -m -u 1000 -g 1000 -s /bin/bash kasa && \
    mkdir -p \
        /mnt/toshi \
        /home/toshi/Belgeler \
        /home/toshi/.local/bin \
        /home/kasa/.local/bin \
        /home/kasa/.local/share/fieldcraft \
        /home/kasa/.config/xdg-desktop-portal \
        /home/kasa/.config/gtk-3.0 \
        /home/kasa/.config/gtk-4.0 \
        /opt/fieldcraft \
        /etc/xdg/openbox \
        /tmp/runtime-kasa && \
    ln -sfn /mnt/toshi/3d /home/toshi/Belgeler/3d && \
    ln -sfn /mnt/toshi/Desktop /home/toshi/Desktop && \
    ln -sfn /mnt/toshi/Desktop /home/toshi/Masaüstü && \
    ln -sfn /mnt/toshi/3d /home/kasa/Toshi-3D && \
    ln -sfn /mnt/toshi/Desktop /home/kasa/Toshi-Desktop && \
    printf '[preferred]\ndefault=gtk\norg.freedesktop.impl.portal.FileChooser=gtk\n' \
        > /home/kasa/.config/xdg-desktop-portal/portals.conf && \
    printf 'file:///home/toshi/Belgeler/3d Toshi 3D (Belgeler/3d)\nfile:///home/toshi/Desktop Toshi Masaüstü (Desktop)\n' \
        > /home/kasa/.config/gtk-3.0/bookmarks && \
    cp /home/kasa/.config/gtk-3.0/bookmarks /home/kasa/.config/gtk-4.0/bookmarks && \
    printf '[Settings]\ngtk-application-prefer-dark-theme=1\n' \
        > /home/kasa/.config/gtk-3.0/settings.ini && \
    chown -R kasa:kasa /home/kasa /home/toshi /mnt/toshi /tmp/runtime-kasa && \
    chmod 700 /tmp/runtime-kasa

# Openbox config: FieldCraft tiled cleanly with docked AI sidebar; file chooser/dialogs centered on top
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-gi \
    gir1.2-gtk-3.0 \
    && rm -rf /var/lib/apt/lists/*

COPY openbox-rc.xml /home/kasa/.config/openbox/rc.xml
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY kasa-session-ctl.py /usr/local/bin/kasa-session-ctl
COPY fieldcraft-window-guard.py /usr/local/bin/fieldcraft-window-guard
COPY fieldcraft-ai-panel.py /usr/local/bin/fieldcraft-ai-panel
COPY bin/fieldcraft-mcp-proxy.py /usr/local/bin/fieldcraft-mcp-proxy
COPY container-fieldcraft-cli.sh /usr/local/bin/fieldcraft-cli

RUN chmod +x /usr/local/bin/entrypoint.sh \
    /usr/local/bin/kasa-session-ctl \
    /usr/local/bin/fieldcraft-window-guard \
    /usr/local/bin/fieldcraft-ai-panel \
    /usr/local/bin/fieldcraft-mcp-proxy \
    /usr/local/bin/fieldcraft-cli && \
    ln -sf /usr/local/bin/fieldcraft-cli /home/kasa/.local/bin/fieldcraft-cli && \
    chown -R kasa:kasa /home/kasa/.config /home/kasa/.local

USER kasa
WORKDIR /home/kasa

ENV HOME=/home/kasa \
    DISPLAY=:1 \
    FIELDCRAFT_ON_KASA=1 \
    FIELDCRAFT_CONTROL_PORT=7070 \
    FIELDCRAFT_RECOVERY_DIR=/home/kasa/.local/share/fieldcraft/recovery \
    FIELDCRAFT_CRASH_DIR=/home/kasa/.local/share/fieldcraft/crashes \
    FIELDCRAFT_IDLE_SHUTDOWN_SEC=180 \
    XDG_DATA_HOME=/home/kasa/.local/share \
    XDG_CONFIG_HOME=/home/kasa/.config \
    XDG_CACHE_HOME=/home/kasa/.cache \
    XDG_RUNTIME_DIR=/tmp/runtime-kasa \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/runtime-kasa/bus \
    XDG_CURRENT_DESKTOP=GNOME \
    PATH=/home/kasa/.local/bin:/usr/local/bin:/usr/bin:/bin

EXPOSE 5902

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
