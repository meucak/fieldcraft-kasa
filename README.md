# FieldCraft Remote Ekosistemi (`fieldcraft-kasa`)

[FieldCraft](https://github.com/tangency-labs/fieldcraft) (açık kaynaklı Rust CAE / FEA / Isı Transferi / Lattice Boltzmann CFD ve all-hex/tet meshleyici) için Kasa (Debian + Docker) üzerinde çalışan ve Toshi'ye düşük gecikmeli, otomatik yeniden bağlanan TigerVNC ince ekranı olarak aktarılan **talep üzerine açılan ve kapatınca Kasa'da tamamen kapanan** uzak masaüstü mimarisi.

`solidcraft-kasa` ekosisteminin en güncel mimarisinin birebir karşılığıdır ve SolidCraft ile yan yana (sıfır port/pencere çakışmasıyla) çalışır.

## Mimari & Özellikler

1. **Talep Üzerine Başlatma & Kapatınca Sıfır Arka Plan Yükü (`restart: "no"`)**
   - FieldCraft kullanılmıyorken Kasa üzerinde **hiçbir konteyner veya süreç çalışmaz** (%0 CPU, 0 MB RAM).
   - Toshi'den `fieldcraft` / `fieldcraft-remote` veya `FieldCraft Remote` uygulama ikonu tıklandığında `fieldcraft-kasa-ctl start` konteyneri anında ayağa kaldırır.
   - Kullanıcı pencereyi hangi yoldan kapatırsa kapatsın:
     - **TigerVNC penceresini kapatma (`X` / `Alt+F4`)** → Kasa'da FieldCraft güvenle kapatılır (`file.save` + `app.quit`/`SIGTERM` ile temiz `on_exit` ve otomatik kurtarma) ve `fieldcraft-kasa` Docker konteyneri derhal durdurulur.
     - **FieldCraft içi kapatma (`X` / `File ▸ Quit`)** → Uygulama temiz çıkınca gözetmen `.session_exit` (`app_exited`) yazar, PID 1'i kapatarak Docker konteynerini durdurur; Toshi istemcisi yeniden bağlanmaya çalışmadan temizce kapanır.
     - **Anlık ağ / Wi-Fi kopması** → Kısa kesintilerde Kasa oturumu korunur ve Toshi otomatik yeniden bağlanır; istemci tamamen kaybolursa `FIELDCRAFT_IDLE_SHUTDOWN_SEC` (varsayılan 180 sn) sonunda (aktif çözücü/mesh işi yoksa) konteyner kendi kendini kapatır.

2. **Kasa Docker Compute Düğümü (`/home/kasa/apps/fieldcraft-kasa/`)**
   - İzole `debian:trixie-slim` konteyneri (`fieldcraft-kasa`), `127.0.0.1:5902` loopback Xvnc (`solidcraft-kasa`'nın `5901` portuyla çakışmaz).
   - Donanımsal OpenGL DRI3 passthrough (`/dev/dri/renderD128`, `WGPU_BACKEND=gl`, erişilemezse otomatik yazılım OpenGL yedeği).
   - Openbox pencere yöneticisi (`io.github.tangencylabs.fieldcraft` çerçevesiz tam ekran; dosya seçici ve diyaloglar `above` katmanında ortalanmış).
   - **Native XDG Desktop Portal (`dbus-daemon` + `xdg-desktop-portal-gtk` + `xdg-desktop-portal`)**: Save / Open diyaloglarında koyu GTK FileChooser ve Toshi yer imleri (`Belgeler/3d`, `Masaüstü`).
   - **`fieldcraft-window-guard`**: Minimize-siyah ekran koruması, VNC yeniden bağlantılarında anında frame tazeleme, açık diyalogları üstte tutma ve sahipsiz oturumlar için boşta kapanma bekçisi.
   - Kalıcı kullanıcı durumu: `FIELDCRAFT_RECOVERY_DIR` ve `FIELDCRAFT_CRASH_DIR` doğrudan `./state` altına bağlıdır; böylece `--control 7070` kanalı açıkken bile `recent.json`, `prefs.json` ve `recovery/` kalıcı olarak korunur.

3. **Canlı Toshi Dosya Köprüsü (SSHFS + systemd Automount)**
   - Kasa host üzerindeki `/home/kasa/mnt/toshi` (`Belgeler/3d` ve `Desktop`) `rslave` bind mount ile konteynere aktarılır.
   - SolidCraft ile kaydettiğiniz `.sc`, `.solidcraft`, `.step`, `.stl`, `.3mf` parçalar FieldCraft'ta anında açılıp çözülebilir.

4. **Dayanıklı Toshi İstemcisi (`toshi-pkg/`) & CLI / MCP / Skills**
   - `fieldcraft-remote` (ve `fieldcraft` kısayolu): Tek örnek (`fcntl.flock`), `kasa-probe` ile otomatik LAN (`kasa-lan`) / Tailscale (`kasa-ts`) seçimi, pasif `/proc/net/tcp` tünel denetimi, ağ kesintilerinde otomatik yeniden bağlanma, pencere başlığı filtresiyle `SolidCraft Remote` ile tam izole çalışma.
   - `bin/fieldcraft-cli-remote` ve resmi FieldCraft agent skilleri (`fieldcraft-meshing`, `fieldcraft-modelling`).

## Kurulum ve Çalıştırma

1. **FieldCraft AppImage Hazırlığı (Kasa):**
   [Resmi FieldCraft sürümlerinden](https://github.com/tangency-labs/fieldcraft/releases/latest) `fieldcraft-*-linux-x86_64.AppImage` dosyasını indirip `SHA256SUMS.txt` ile doğrulayın ve çıkarın:
   ```bash
   chmod +x fieldcraft.AppImage && ./fieldcraft.AppImage --appimage-extract
   ```

2. **Docker İmajını Derleme (Kasa):**
   ```bash
   docker compose build
   ```
   *(Konteyneri sürekli açık bırakmak gerekmez; Toshi'den açıldığında otomatik başlar ve kapatıldığında otomatik durur.)*

3. **Toshi İstemcisini Kurma:**
   - `toshi-pkg/fieldcraft-remote` → `/home/toshi/.local/bin/fieldcraft-remote` (ve `fieldcraft` sembolik bağı)
   - `toshi-pkg/fieldcraft-remote.desktop` → `/home/toshi/.local/share/applications/fieldcraft-remote.desktop`
   - `toshi-pkg/fieldcraft-remote.png` → `/home/toshi/.local/share/icons/hicolor/256x256/apps/fieldcraft-remote.png`

4. **Terminal Komutları:**
   - **Toshi:** `fieldcraft` veya `fieldcraft-remote [dosya]`
   - **Kasa:** `fieldcraft` (Toshi'de açar), `fieldcraft start`, `fieldcraft stop`, `fieldcraft status`, `fieldcraft cli ...`, `fieldcraft mcp`

5. **Testleri Çalıştırma:**
   ```bash
   python3 -m unittest discover -s tests -v
   ```
