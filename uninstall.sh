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
        if (d.wallpaperPlugin !== '$PLUGIN_ID') return;   // not ours (any more): leave what the user picked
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
read_look() {   # prints the scheme and the theme of a saved record
    python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print(s["scheme"]); print(s["theme"])' "$1" 2>/dev/null
}
kde_look() {    # KDE's current scheme and theme, with its defaults for unset keys
    NOW_SCHEME="$(kreadconfig5 --file kdeglobals --group General --key ColorScheme 2>/dev/null)" \
        && NOW_THEME="$(kreadconfig5 --file plasmarc --group Theme --key name 2>/dev/null)" || return 1
    NOW_SCHEME="${NOW_SCHEME:-BreezeLight}" NOW_THEME="${NOW_THEME:-default}"
}
ours() { [[ "$NOW_SCHEME" == CyberHUD* || "$NOW_THEME" == cyberhud-* ]]; }
SAVED_LOOK=()
[ -f "$RESKIN" ] && mapfile -t SAVED_LOOK < <(read_look "$RESKIN")
if [ "${#SAVED_LOOK[@]}" != 2 ] && kde_look && ours; then
    # KDE is in a corp's colors with no usable record: the last seen copy of the user's own says where to go
    say "KDE is on $NOW_SCHEME / $NOW_THEME with no takeover record"
    mapfile -t SAVED_LOOK < <(read_look "$STATE_DIR/reskin-user.json")
    if [ "${#SAVED_LOOK[@]}" != 2 ]; then
        COLORS_OK=0 SCHEME="your own scheme" THEME="theme" RESKIN="$STATE_DIR"
    fi
fi
if [ "${#SAVED_LOOK[@]}" = 2 ]; then
    SCHEME="${SAVED_LOOK[0]}" THEME="${SAVED_LOOK[1]}"
    say "Restoring color scheme $SCHEME and Plasma theme $THEME"
    # no X connection: the X side of a color change crashes Chrome (see Reskin in the backend)
    env DISPLAY= XAUTHORITY= WAYLAND_DISPLAY= QT_QPA_PLATFORM=offscreen plasma-apply-colorscheme "$SCHEME" >/dev/null 2>&1 || true
    plasma-apply-desktoptheme "$THEME" >/dev/null 2>&1 || true
    # the apply commands' exit codes can't be trusted ("already set" fails too), so read back
    if kde_look && [ "$NOW_SCHEME" = "$SCHEME" ] && [ "$NOW_THEME" = "$THEME" ]; then
        rm -f "$RESKIN"
    else
        COLORS_OK=0
    fi
fi
# KDE's GTK sync, if a takeover paused it. Resuming rewrites files that crash a running Chromium
# app, so with one running it waits for the next login, when kded starts it anyway.
if [ -f "$STATE_DIR/gtk-paused" ] && ! grep -qs -e /libqt5_shim.so -e /libqt6_shim.so /proc/[0-9]*/maps; then
    gdbus call --session --dest org.kde.kded5 --object-path /kded --method org.kde.kded5.loadModule gtkconfig >/dev/null 2>&1 || true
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
