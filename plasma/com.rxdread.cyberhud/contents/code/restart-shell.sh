#!/bin/sh
# Restart plasmashell for the wallpaper watchdog (main.qml), when reloading the page didn't
# bring it back. At most once per 30 minutes, and only one screen's wallpaper gets to do it.
# Runs detached (setsid -f): plasmashell kills the processes it started when it quits.
d="${XDG_STATE_HOME:-$HOME/.local/state}/cyberhud"
mkdir -p "$d"
exec 9>"$d/watchdog.lock"
flock -n 9 || exit 0
if [ -n "$(find "$d/watchdog-restart" -mmin -30 2>/dev/null)" ]; then
    logger -t cyberhud "watchdog: plasmashell was restarted under 30 min ago, not again"
    exit 0
fi
touch "$d/watchdog-restart"
logger -t cyberhud "watchdog: restarting plasmashell"
exec 9>&-   # don't hand the lock to the new plasmashell
# As a systemd unit, stopping plasmashell kills its whole cgroup, setsid or not, so a detached
# kstart5 would never run and the desktop stays gone. Let the systemd manager do the restart.
if systemctl --user -q is-active plasma-plasmashell.service; then
    systemctl --user restart --no-block plasma-plasmashell.service
else
    setsid -f sh -c 'kquitapp5 plasmashell; sleep 2; exec kstart5 plasmashell' </dev/null >/dev/null 2>&1
fi
