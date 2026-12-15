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
# KDE reskin during takeovers: as asked, else as the last install left it, else on
if [ -z "${CYBERHUD_RESKIN:-}" ] && [ -f "$UNIT" ]; then
    CYBERHUD_RESKIN="$(sed -n 's/^Environment=CYBERHUD_RESKIN=//p' "$UNIT" | tail -n1)"
fi
case "${CYBERHUD_RESKIN:-1}" in
    0|1) RESKIN="${CYBERHUD_RESKIN:-1}" ;;
    *) echo "CYBERHUD_RESKIN must be 0 or 1, not '$CYBERHUD_RESKIN'" >&2; exit 1 ;;
esac
APPLETSRC="${XDG_CONFIG_HOME:-$HOME/.config}/plasma-org.kde.plasma.desktop-appletsrc"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] && (( PORT >= 1 && PORT <= 65535 )) || die "CYBERHUD_PORT must be a port number (1-65535), got: $PORT"
plasma_js() { qdbus org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript "$1"; }

# the interpreter the service will run, so the check below tests the same one
PY=/usr/bin/python3
[ -x "$PY" ] || PY="$(command -v python3)" || die "python3 not found"

# ---------------------------------------------------------------- checks
say "Checking requirements"
"$PY" -c 'import psutil' 2>/dev/null || die "psutil missing for $PY: sudo apt install python3-psutil"
compgen -G '/usr/lib*/qt5/qml/QtWebEngine' >/dev/null || compgen -G '/usr/lib/*/qt5/qml/QtWebEngine' >/dev/null \
    || die "QtWebEngine QML missing: sudo apt install qml-module-qtwebengine"
command -v kpackagetool5 >/dev/null || die "kpackagetool5 not found (Plasma 5 required)"
command -v qdbus >/dev/null || die "qdbus not found: sudo apt install qdbus-qt5"
command -v curl >/dev/null || die "curl not found: sudo apt install curl"
# without these it still runs, with a feature missing
want() { command -v "$1" >/dev/null || say "Note: $1 not found, so $2"; }
want gdbus "the lock state isn't known at startup and KDE's GTK sync can't be paused"
want dbus-monitor "the page keeps drawing while the screen is locked"
want xprop "fullscreen windows don't pause the page (install x11-utils)"
want xwininfo "fullscreen windows don't pause the page (install x11-utils)"
want xset "the watchdog's log can't say if the monitor was on (install x11-xserver-utils)"
want flock "the watchdog can't restart plasmashell (install util-linux)"
want kreadconfig5 "takeovers can't recolor KDE"
want plasma-apply-colorscheme "takeovers can't recolor KDE"
want plasma-apply-desktoptheme "takeovers can't recolor KDE"
plasma_js 'print("ok")' >/dev/null 2>&1 || die "plasmashell is not reachable over D-Bus (is Plasma running?)"

# ---------------------------------------------------------------- remember the current wallpaper
# Written to a temp file and moved into place only once it is valid, so an interrupted or
# failed run never leaves a broken save behind that later runs would keep.
SAVED="$STATE_DIR/previous-wallpaper.json"
valid_json() { "$PY" -c 'import json,sys; json.load(open(sys.argv[1]))' "$1" 2>/dev/null; }
mkdir -p "$STATE_DIR"
rm -f "$SAVED.tmp"
if [ -f "$SAVED" ] && valid_json "$SAVED"; then
    say "Previous wallpaper already saved (keeping the original): $SAVED"
else
    [ -f "$SAVED" ] && say "Saved wallpaper settings are unreadable; saving them again"
    say "Saving current wallpaper settings"
    # a desktop already showing CyberHUD (state lost after an earlier install) is saved as
    # the default Image wallpaper, so uninstall never "restores" the plugin it removes
    plasma_js "
        var out = [];
        desktops().forEach(function (d) {
            var mine = d.wallpaperPlugin === '$PLUGIN_ID';
            var plugin = mine ? 'org.kde.image' : d.wallpaperPlugin;
            d.currentConfigGroup = ['Wallpaper', plugin, 'General'];
            out.push({ id: d.id, screen: d.screen, plugin: plugin, image: String(d.readConfig('Image', '')) });
        });
        print(JSON.stringify(out));" > "$SAVED.tmp" || { rm -f "$SAVED.tmp"; die "could not read the current wallpaper settings"; }
    valid_json "$SAVED.tmp" || { rm -f "$SAVED.tmp"; die "could not read the current wallpaper settings"; }
    # keep the oldest full-config backup: it is the one from before CyberHUD was ever installed
    [ -f "$STATE_DIR/plasma-appletsrc.backup" ] || cp -a "$APPLETSRC" "$STATE_DIR/plasma-appletsrc.backup"
    mv "$SAVED.tmp" "$SAVED"
fi

# ---------------------------------------------------------------- files
say "Installing backend and dashboard to $DEST"
mkdir -p "$DEST"
rm -rf "$DEST/backend" "$DEST/web"
cp -r "$HERE/backend" "$HERE/web" "$DEST/"
rm -rf "$DEST/backend/__pycache__"

# ---------------------------------------------------------------- settings
# yours to edit (see README, "Weather and tech news"), so never overwritten
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/cyberhud/config.json"
if [ ! -e "$CONF" ]; then
    mkdir -p "$(dirname "$CONF")"
    printf '{\n  "town": "",\n  "units": "us"\n}\n' > "$CONF"
    say "Set your town for the weather in $CONF"
fi

# ---------------------------------------------------------------- service
say "Installing systemd user service"
mkdir -p "$UNIT_DIR"
# drop any old enablement first: earlier versions were wanted by default.target
systemctl --user disable cyberhud.service >/dev/null 2>&1 || true
# Tied to the desktop session: starts once it is up (DISPLAY etc. known), stops at logout.
# The start limit stops an endless restart loop if it can't start (e.g. the port is busy).
cat > "$UNIT" <<EOF
[Unit]
Description=CyberHUD wallpaper stats backend
Documentation=file://$DEST/README.md
PartOf=graphical-session.target
After=graphical-session.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
ExecStart="$PY" "$DEST/backend/cyberhud_server.py"
Environment=CYBERHUD_PORT=$PORT
Environment=CYBERHUD_RESKIN=$RESKIN
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=3
Nice=10
CPUQuota=10%
MemoryMax=200M

[Install]
WantedBy=graphical-session.target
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
# keep a Dashboard URL the user has customized (?fps=12&rain=0 ...): only its port is
# updated, and only for the local backend; an empty one gets the default
plasma_js "
    desktops().forEach(function (d) {
        d.currentConfigGroup = ['Wallpaper', '$PLUGIN_ID', 'General'];
        var url = String(d.readConfig('Url', ''));
        url = url ? url.replace(/^(https?:\/\/(?:127\.0\.0\.1|localhost)):\d+/, function (m, base) { return base + ':$PORT'; })
                  : 'http://127.0.0.1:$PORT/';
        d.wallpaperPlugin = '$PLUGIN_ID';
        d.currentConfigGroup = ['Wallpaper', '$PLUGIN_ID', 'General'];
        d.writeConfig('Url', url);
        d.reloadConfig();
    });" >/dev/null

say "Done. To undo everything: $HERE/uninstall.sh"
