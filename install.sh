#!/usr/bin/env bash
# Install CyberHUD: the stats backend (systemd --user service), the dashboard
# page, and the Plasma 5 wallpaper plugin, then make it the wallpaper on every
# desktop. Re-running it upgrades in place. No sudo needed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ID="com.rxdread.cyberhud"
PORT="${CYBERHUD_PORT:-47800}"
DEST="$HOME/.local/share/cyberhud"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/cyberhud"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/cyberhud.service"
APPLETSRC="${XDG_CONFIG_HOME:-$HOME/.config}/plasma-org.kde.plasma.desktop-appletsrc"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
plasma_js() { qdbus org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript "$1"; }

# ---------------------------------------------------------------- checks
say "Checking requirements"
python3 -c 'import psutil' 2>/dev/null || die "python3-psutil missing: sudo apt install python3-psutil"
[ -d /usr/lib/x86_64-linux-gnu/qt5/qml/QtWebEngine ] || die "QtWebEngine QML missing: sudo apt install qml-module-qtwebengine"
command -v kpackagetool5 >/dev/null || die "kpackagetool5 not found (Plasma 5 required)"
command -v qdbus >/dev/null || die "qdbus not found: sudo apt install qdbus-qt5"
plasma_js 'print("ok")' >/dev/null 2>&1 || die "plasmashell is not reachable over D-Bus (is Plasma running?)"

# ---------------------------------------------------------------- remember the current wallpaper
mkdir -p "$STATE_DIR"
if [ -f "$STATE_DIR/previous-wallpaper.json" ]; then
    say "Previous wallpaper already saved (keeping the original): $STATE_DIR/previous-wallpaper.json"
else
    say "Saving current wallpaper settings"
    plasma_js '
        var out = [];
        desktops().forEach(function (d) {
            d.currentConfigGroup = ["Wallpaper", d.wallpaperPlugin, "General"];
            out.push({ id: d.id, screen: d.screen, plugin: d.wallpaperPlugin, image: String(d.readConfig("Image", "")) });
        });
        print(JSON.stringify(out));' > "$STATE_DIR/previous-wallpaper.json"
    cp -a "$APPLETSRC" "$STATE_DIR/plasma-appletsrc.backup"
    python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$STATE_DIR/previous-wallpaper.json" \
        || die "could not read the current wallpaper settings"
fi

# ---------------------------------------------------------------- files
say "Installing backend and dashboard to $DEST"
mkdir -p "$DEST"
rm -rf "$DEST/backend" "$DEST/web"
cp -r "$HERE/backend" "$HERE/web" "$DEST/"
rm -rf "$DEST/backend/__pycache__"

# ---------------------------------------------------------------- service
say "Installing systemd user service"
mkdir -p "$UNIT_DIR"
cat > "$UNIT" <<EOF
[Unit]
Description=CyberHUD wallpaper stats backend
Documentation=file://$DEST/README.md

[Service]
ExecStart=/usr/bin/python3 $DEST/backend/cyberhud_server.py
Environment=CYBERHUD_PORT=$PORT
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=3
Nice=10
CPUQuota=10%
MemoryMax=200M

[Install]
WantedBy=default.target
EOF
cp "$HERE/README.md" "$DEST/README.md" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable cyberhud.service >/dev/null
systemctl --user restart cyberhud.service

for _ in $(seq 1 20); do
    curl -fs "http://127.0.0.1:$PORT/api/stats" >/dev/null 2>&1 && break
    sleep 0.5
done
curl -fs "http://127.0.0.1:$PORT/api/stats" >/dev/null || die "backend did not start: journalctl --user -u cyberhud"
say "Backend up on http://127.0.0.1:$PORT/"

# ---------------------------------------------------------------- plasma plugin
say "Installing Plasma wallpaper plugin $PLUGIN_ID"
if kpackagetool5 --type Plasma/Wallpaper --list 2>/dev/null | grep -qx "$PLUGIN_ID"; then
    kpackagetool5 --type Plasma/Wallpaper --upgrade "$HERE/plasma/$PLUGIN_ID" >/dev/null
else
    kpackagetool5 --type Plasma/Wallpaper --install "$HERE/plasma/$PLUGIN_ID" >/dev/null
fi

say "Setting CyberHUD as the wallpaper on all desktops"
plasma_js "
    desktops().forEach(function (d) {
        d.wallpaperPlugin = '$PLUGIN_ID';
        d.currentConfigGroup = ['Wallpaper', '$PLUGIN_ID', 'General'];
        d.writeConfig('Url', 'http://127.0.0.1:$PORT/');
        d.reloadConfig();
    });" >/dev/null

say "Done. To undo everything: $HERE/uninstall.sh"
