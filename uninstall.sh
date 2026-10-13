#!/usr/bin/env bash
# Remove CyberHUD and restore the wallpaper that was set before install.sh ran.
set -euo pipefail

PLUGIN_ID="com.rxdread.cyberhud"
DEST="$HOME/.local/share/cyberhud"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/cyberhud"
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/cyberhud.service"
SAVED="$STATE_DIR/previous-wallpaper.json"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
plasma_js() { qdbus org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript "$1"; }

# ---------------------------------------------------------------- wallpaper first, while the plugin still exists
if [ -f "$SAVED" ] && python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$SAVED" 2>/dev/null; then
    say "Restoring previous wallpaper from $SAVED"
    PREV="$(cat "$SAVED")"
else
    say "No readable saved wallpaper; falling back to the Image wallpaper plugin"
    PREV='[]'
fi
plasma_js "
    var saved = $PREV;
    var byId = {};
    saved.forEach(function (s) { byId[s.id] = s; });
    var fallback = saved.length ? saved[0] : { plugin: 'org.kde.image', image: '' };
    desktops().forEach(function (d) {
        if (d.wallpaperPlugin !== '$PLUGIN_ID' && !byId[d.id]) return;   // untouched desktop
        var s = byId[d.id] || fallback;
        if (s.plugin === '$PLUGIN_ID') s = { plugin: 'org.kde.image', image: '' };   // saved by an older install.sh
        d.wallpaperPlugin = s.plugin;
        if (s.image) {
            d.currentConfigGroup = ['Wallpaper', s.plugin, 'General'];
            d.writeConfig('Image', s.image);
        }
        d.reloadConfig();
    });" >/dev/null && RESTORED=1 || RESTORED=0

# ---------------------------------------------------------------- service
say "Stopping and removing the backend service"
systemctl --user disable --now cyberhud.service >/dev/null 2>&1 || true
rm -f "$UNIT"
systemctl --user daemon-reload
systemctl --user reset-failed cyberhud.service >/dev/null 2>&1 || true

# ---------------------------------------------------------------- KDE colors (after the service stops, so it can't switch them again)
RESKIN="$STATE_DIR/reskin.json"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
COLORS_OK=1
if [ -f "$RESKIN" ] && mapfile -t SAVED_LOOK < <(python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print(s["scheme"]); print(s["theme"])' "$RESKIN" 2>/dev/null) \
        && [ "${#SAVED_LOOK[@]}" = 2 ]; then
    SCHEME="${SAVED_LOOK[0]}" THEME="${SAVED_LOOK[1]}"
    say "A corporate takeover is on: restoring color scheme $SCHEME and Plasma theme $THEME"
    plasma-apply-colorscheme "$SCHEME" >/dev/null 2>&1 || true
    plasma-apply-desktoptheme "$THEME" >/dev/null 2>&1 || true
    # the apply commands' exit codes can't be trusted ("already set" fails too), so read back
    if NOW_SCHEME="$(kreadconfig5 --file kdeglobals --group General --key ColorScheme 2>/dev/null)" \
            && NOW_THEME="$(kreadconfig5 --file plasmarc --group Theme --key name 2>/dev/null)" \
            && [ "${NOW_SCHEME:-BreezeLight}" = "$SCHEME" ] && [ "${NOW_THEME:-default}" = "$THEME" ]; then
        rm -f "$RESKIN"
    else
        COLORS_OK=0
    fi
fi
if [ "$COLORS_OK" = 1 ]; then
    rm -f "$DATA"/color-schemes/CyberHUD*.colors
    rm -rf "$DATA"/plasma/desktoptheme/cyberhud-*
fi

# ---------------------------------------------------------------- plugin and files
say "Removing Plasma wallpaper plugin"
kpackagetool5 --type Plasma/Wallpaper --remove "$PLUGIN_ID" >/dev/null 2>&1 || true

rm -rf "$DEST"
if [ "$COLORS_OK" = 0 ]; then
    say "Could not confirm KDE is back on $SCHEME / $THEME, so the takeover colors and $RESKIN are kept."
    say "Run this script again once Plasma is up, or pick your color scheme and Plasma theme in System Settings."
fi
if [ "$RESTORED" = 1 ]; then
    [ "$COLORS_OK" = 1 ] && rm -rf "$STATE_DIR"
    say "CyberHUD removed and previous wallpaper restored."
else
    say "CyberHUD removed, but plasmashell could not be reached to restore the wallpaper."
    say "Your saved settings are kept in $STATE_DIR (plasma-appletsrc.backup is the full Plasma config)."
    say "Set it via Desktop > Configure Desktop and Wallpaper, or run this script again once Plasma is up."
fi
