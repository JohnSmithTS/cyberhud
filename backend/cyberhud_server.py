#!/usr/bin/env python3
"""CyberHUD stats backend.

Collects system stats once per second and serves them, together with the
dashboard page, on 127.0.0.1 only:

    GET /              -> web/index.html (the dashboard)
    GET /api/stats     -> latest snapshot as JSON
    GET /api/history   -> recent history for pre-filling the graphs
    GET /api/feeds     -> the weather and the tech headlines (see Feeds)
    GET /api/lock      -> whether the screen is locked (asked by the wallpaper's watchdog)
    POST /api/event    -> the page reports an event starting or being postponed (logged)
    POST /api/schedule -> the page sets when the next event of a kind is due (kept on disk)
    POST /api/takeover -> the page sets which corp has taken the HUD over, and until when (kept on disk)
    POST /api/chase    -> the page sets when a getaway chase started and when it ends (kept on disk)

The snapshot is serialised once per tick, so any number of viewers (one per
monitor) costs nothing extra.

Everything stays on this machine except the two feeds, which fetch public pages: news sites'
RSS, and Open-Meteo's forecast for the town in ~/.config/cyberhud/config.json (none set: no request).
"""

import configparser
import ctypes
import getpass
import html
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ElementTree
import zlib
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode

import psutil

HOST = "127.0.0.1"
PORT = int(os.environ.get("CYBERHUD_PORT", "47800"))
WEB_DIR = os.path.realpath(os.environ.get(
    "CYBERHUD_WEB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")))

TICK = 1.0              # seconds between samples
PROC_EVERY = 3          # ticks between process scans (they are the costliest part)
DISK_EVERY = 10         # seconds between filesystem usage checks (statvfs on a NAS is a network call)
MEDIA_EVERY = 1.0       # seconds between media player polls
FULLSCREEN_EVERY = 2.0  # seconds between fullscreen-window checks
HISTORY_LEN = 180       # samples kept for /api/history
GPU_STALE = 5.0         # seconds without a GPU sample before its values show as unknown
DESKTOP_GLITCH_GAP = 90  # Show Desktop plays a minor glitch only if no event started this long ago (s)
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "cyberhud")
CONFIG_FILE = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "cyberhud", "config.json")
NEWS_EVERY = 20 * 60    # seconds between news fetches
WEATHER_EVERY = 15 * 60  # and between forecasts
FEED_RETRY = 60         # first wait after a failed fetch (s); doubles up to the normal gap
NEWS_RETRY = 120        # when only some of the news sites answered, ask the others again after this (s)
FEED_MAX = 4_000_000    # largest answer accepted, in bytes
RESKIN = os.environ.get("CYBERHUD_RESKIN", "1") != "0"   # corporate takeovers recolor KDE too (0 = wallpaper only)
CORP_REST = 8 * 3600    # no new corporate takeover this soon after one ends (s)
RESKIN_EVERY = 5.0      # seconds between checks whether a takeover started or ended
RESTORE_TRIES = 12      # failed restores before giving up until the next start (about an hour, backing off)
RESTORE_MAX_WAIT = 600  # longest wait between those tries (s)
LOST_RECORD_EVERY = 60  # seconds between checks for KDE left in our colors with no record

LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs", "ntfs", "ntfs3", "fuseblk", "exfat"}
NET_FS = {"cifs", "smb3", "nfs", "nfs4", "fuse.sshfs"}


# ---------------------------------------------------------------- GPU (NVML)

class _Util(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Mem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class NvidiaGPU:
    """Minimal NVML binding via ctypes, so no extra Python package is needed."""

    def __init__(self):
        self.lib = ctypes.CDLL("libnvidia-ml.so.1")
        if self.lib.nvmlInit_v2() != 0:
            raise OSError("nvmlInit failed")
        count = ctypes.c_uint()
        if self.lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
            raise OSError("no NVIDIA GPU")
        self.handle = ctypes.c_void_p()
        if self.lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.handle)) != 0:
            raise OSError("no handle for GPU 0")
        buf = ctypes.create_string_buffer(96)
        self.lib.nvmlDeviceGetName(self.handle, buf, 96)
        self.name = buf.value.decode(errors="replace")
        limit = self._uint("nvmlDeviceGetEnforcedPowerLimit")
        self.power_limit = limit / 1000 if limit is not None else None
        self.slow = {"fan": None, "power": None}
        self.calls = 0

    def _uint(self, fn, *args):
        val = ctypes.c_uint()
        if getattr(self.lib, fn)(self.handle, *args, ctypes.byref(val)) != 0:
            return None
        return val.value

    def sample(self):
        util, mem = _Util(), _Mem()
        ok_util = self.lib.nvmlDeviceGetUtilizationRates(self.handle, ctypes.byref(util)) == 0
        ok_mem = self.lib.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(mem)) == 0
        if self.calls % 3 == 0:     # fan and power queries cost ~2 ms each, so refresh them less often
            power = self._uint("nvmlDeviceGetPowerUsage")
            self.slow = {"fan": self._uint("nvmlDeviceGetFanSpeed"),
                         "power": power / 1000 if power is not None else None}
        self.calls += 1
        return {
            "name": self.name,
            "util": util.gpu if ok_util else None,
            "mem_used": mem.used if ok_mem else None,
            "mem_total": mem.total if ok_mem else None,
            "temp": self._uint("nvmlDeviceGetTemperature", 0),       # NVML_TEMPERATURE_GPU
            "fan": self.slow["fan"],
            "power": self.slow["power"],                             # W
            "power_limit": self.power_limit,
        }


# ---------------------------------------------------------------- screen lock

class LockWatcher:
    """Tracks the session screen-lock state by listening for the
    org.freedesktop.ScreenSaver ActiveChanged signal (no polling)."""

    def __init__(self):
        self.locked = False
        threading.Thread(target=self._run, daemon=True).start()

    def _query(self):
        try:
            out = subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.freedesktop.ScreenSaver",
                 "--object-path", "/ScreenSaver", "--method", "org.freedesktop.ScreenSaver.GetActive"],
                capture_output=True, text=True, timeout=5).stdout
            self.locked = "true" in out
        except (OSError, subprocess.SubprocessError):
            pass

    def _run(self):
        while True:
            self._query()
            try:
                proc = subprocess.Popen(
                    ["dbus-monitor", "--session",
                     "type='signal',interface='org.freedesktop.ScreenSaver',member='ActiveChanged'"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in proc.stdout:
                    line = line.strip()
                    if line.startswith("boolean "):
                        self.locked = line == "boolean true"
                proc.wait()
            except OSError:
                pass
            time.sleep(10)  # monitor died (e.g. bus restart); reconnect


# ---------------------------------------------------------------- fullscreen

class FullscreenWatcher:
    """Geometry [x, y, w, h] of the focused window while it is fullscreen (a game, a
    fullscreen video), else None. The wallpaper on that screen is hidden then, so the
    page stops drawing there, the same as when locked."""

    X_VARS = ("DISPLAY", "XAUTHORITY")

    def __init__(self, locker, on_desktop=None):
        self.active = None
        self.locker = locker
        self.env = None
        self.showing_desktop = False
        self.on_desktop = on_desktop    # called when Show Desktop is switched on
        if shutil.which("xprop") and shutil.which("xwininfo"):
            threading.Thread(target=self._run, daemon=True).start()

    def _x_env(self):
        """DISPLAY/XAUTHORITY of the current session. systemd's copy comes first: it is
        updated at each login, while ours is whatever was set when the service started.
        Looked up again whenever an X call fails (e.g. a new login token after re-login)."""
        found = {}
        try:
            out = subprocess.run(["systemctl", "--user", "show-environment"],
                                 capture_output=True, text=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            k, _, v = line.partition("=")
            if k in self.X_VARS and v:
                found[k] = v
        if "DISPLAY" not in found:
            found = {k: os.environ[k] for k in self.X_VARS if os.environ.get(k)}
        return {**os.environ, **found} if "DISPLAY" in found else None

    def _x(self, *cmd):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=2, env=self.env)
        if r.returncode != 0:
            raise subprocess.SubprocessError(f"{cmd[0]}: {r.stderr.strip() or r.returncode}")
        return r.stdout

    def _check(self):
        root = self._x("xprop", "-root", "_NET_ACTIVE_WINDOW", "_NET_SHOWING_DESKTOP")
        showing = bool(re.search(r"_NET_SHOWING_DESKTOP\(CARDINAL\) = 1", root))
        if showing and not self.showing_desktop and self.on_desktop:
            self.on_desktop()
        self.showing_desktop = showing
        m = re.search(r"window id # (0x[0-9a-f]+)", root)
        if not m or int(m.group(1), 16) == 0:
            return None
        if "_NET_WM_STATE_FULLSCREEN" not in self._x("xprop", "-id", m.group(1), "_NET_WM_STATE"):
            return None
        info = self._x("xwininfo", "-id", m.group(1))
        geo = [re.search(rf"{k}:\s+(-?\d+)", info) for k in
               ("Absolute upper-left X", "Absolute upper-left Y", "Width", "Height")]
        return [int(g.group(1)) for g in geo] if all(geo) else [0, 0, 0, 0]  # unknown: covers all

    def _run(self):
        while True:
            if self.env is None:
                self.env = self._x_env()
            if self.env is None or self.locker.locked:  # no X yet; or locked, which pauses the page anyway
                self.active = None
            else:
                try:
                    self.active = self._check()
                except (OSError, subprocess.SubprocessError):
                    self.active = None
                    self.env = None     # display or login token may have changed: look it up again
            time.sleep(FULLSCREEN_EVERY)


# ---------------------------------------------------------------- event schedule

class Schedule:
    """When the next event of each kind is due (unix time), which corp has taken the
    HUD over until when, and when a getaway chase runs. Shared by every open page and kept on disk, so a reload
    (reinstall, login, Plasma restart) doesn't restart the countdown or drop the
    takeover. The pages pick the values; this only stores them."""

    KINDS = ("major", "minor", "corp", "getaway")
    CHASE_MAX = 2 * 3600    # longest chase accepted, in seconds

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.due = {k: None for k in self.KINDS}
        self.started = {k: 0.0 for k in self.KINDS}    # when one last started (s, unix)
        self.takeover = None    # {"corp": name, "until": unix time}; kept after it ends, so the next one differs
        self.chase = None       # {"start": unix time, "until": unix time}; never reskins KDE
        try:
            with open(path) as f:
                saved = json.load(f)
            now = time.time()
            for k in self.KINDS:
                t = saved.get(k)
                if isinstance(t, (int, float)):
                    # long overdue (the machine was off): due again a few minutes after login
                    self.due[k] = t if t > now - 600 else now + random.uniform(120, 600)
            tk = saved.get("takeover")
            if isinstance(tk, dict) and isinstance(tk.get("corp"), str) and isinstance(tk.get("until"), (int, float)):
                self.takeover = {"corp": tk["corp"], "until": tk["until"]}
            ch = saved.get("chase")
            if isinstance(ch, dict) and self._chase_ok(ch.get("start"), ch.get("until"), now):
                self.chase = {"start": ch["start"], "until": ch["until"]}
        except (OSError, ValueError, AttributeError):
            pass

    def get(self):
        with self.lock:
            return dict(self.due, takeover=self.takeover, chase=self.chase)

    def set(self, kind, at):
        now = time.time()
        if kind not in self.KINDS or not (now - 86400 < at < now + 30 * 86400):
            return False
        with self.lock:
            # one corp a day, even if a page with an old schedule asks for another
            if kind == "corp" and self.takeover and at < self.takeover["until"] + CORP_REST:
                return False
            self.due[kind] = at
            self._save()
        return True

    def set_takeover(self, corp, until):
        now = time.time()
        if not re.fullmatch(r"[a-z]{1,16}", corp) or not (now - 86400 < until < now + 86400):
            return False
        with self.lock:
            self.takeover = {"corp": corp, "until": until}
            self._save()
        return True

    @classmethod
    def _chase_ok(cls, start, until, now):
        nums = all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in (start, until))
        return nums and now - 86400 < start <= until < now + 86400 and until - start <= cls.CHASE_MAX

    def set_chase(self, start, until):
        if not self._chase_ok(start, until, time.time()):
            return False
        with self.lock:
            self.chase = {"start": start, "until": until}
            self._save()
        return True

    def ran(self, kind):
        if kind in self.KINDS:
            self.started[kind] = time.time()

    def desktop_shown(self):
        """Show Desktop: play a minor glitch now, unless an event ran a moment ago."""
        now = time.time()
        if now - max(self.started.values()) < DESKTOP_GLITCH_GAP:
            return
        if self.set("minor", now):
            print("event: desktop shown, minor due now", flush=True)

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(dict(self.due, takeover=self.takeover, chase=self.chase), f)
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"schedule not saved: {e!r}", flush=True)


# ---------------------------------------------------------------- corporate takeover: KDE colors

class Reskin:
    """While a corp has taken the HUD over, KDE wears its colors too: a color scheme
    (windows, apps) and a Plasma theme (taskbar, popups), generated from the corp's
    palette. The user's own scheme and theme are saved to disk before the first switch
    and put back when the takeover ends, when the backend stops (logout, reinstall; it
    takes over again on the next start if the hour isn't over), or at the next start if
    the machine went down mid-takeover."""

    # bg, accent, second, hot, text, dim: the same palettes as the :root[data-corp] rules in index.html
    PALETTES = {
        "arasaka":  ("#070103", "#FF1F35", "#E8EDF2", "#FF7A59", "#FFF2F2", "#6e4049"),
        "militech": ("#040602", "#F2B10A", "#A9CC5A", "#E8572E", "#EEF3E2", "#5b6648"),
        "shinra":   ("#0A0405", "#E0222F", "#E8C06A", "#3DFFA0", "#F7EEDD", "#6e5544"),
        "weyland":  ("#070500", "#F5B400", "#74FF82", "#FF7A1A", "#FFF6DC", "#6a5e38"),
        "tessier":  ("#04030C", "#DCE5FF", "#7EA9FF", "#C58CFF", "#F3F5FF", "#4d5180"),
    }
    TEMPLATE = "/usr/share/color-schemes/BreezeDark.colors"

    def __init__(self, schedule):
        self.schedule = schedule
        self.state_path = os.path.join(STATE_DIR, "reskin.json")    # {"corp", "scheme", "theme"} while reskinned
        self.user_path = os.path.join(STATE_DIR, "reskin-user.json")    # {"scheme", "theme"}: the user's own, last seen
        self.gtk_path = os.path.join(STATE_DIR, "gtk-paused")    # there while KDE's GTK sync is paused
        self.gtk_tried = 0.0
        self.lost_checked = 0.0
        self.restore_tries = 0
        self.restore_at = 0.0   # no new try before this
        self.lock = threading.Lock()    # a check and the restore at shutdown never overlap
        self.stopped = False
        self.data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                with self.lock:
                    if self.stopped:
                        return
                    self.check()
            except Exception as e:  # never take the backend down over a theme
                print(f"reskin failed: {e!r}", flush=True)
            time.sleep(RESKIN_EVERY)

    def check(self):
        tk = self.schedule.get()["takeover"]
        want = tk["corp"] if RESKIN and tk and tk["until"] > time.time() and tk["corp"] in self.PALETTES else None
        state = self._load()
        have = state and state.get("corp")
        if want == have:
            if not state:
                lost = self._lost_record()
                if lost:
                    self._save(lost)
                    self._retry_restore(lost)
                else:
                    self._resume_gtk()
            return
        if want:
            self.restore_tries = 0
            self.restore_at = 0.0
            if not state:   # first switch: remember what to go back to
                state = self._users_own()
                if not state:
                    return  # can't tell what the user's theme is: no reskin (tried again next check)
            name = "CyberHUD" + want.capitalize()
            self._write_files(want, name)
            state["corp"] = want
            self._save(state)       # saved before switching, so a crash mid-switch still restores
            self._pause_gtk()
            self._apply(name, "cyberhud-" + want)
            print(f"reskin: {want}", flush=True)
        else:
            self._retry_restore(state)

    def _retry_restore(self, state):
        """Restore, backing off while it fails. It gives up in the end, as a scheme that can't
        be applied (its file was deleted) would otherwise overrule the user forever."""
        if self.restore_tries >= RESTORE_TRIES:
            self._resume_gtk()
            return
        if time.time() < self.restore_at or self._restore(state):
            return
        self.restore_tries += 1
        self.restore_at = time.time() + min(RESKIN_EVERY * 2 ** self.restore_tries, RESTORE_MAX_WAIT)
        if self.restore_tries >= RESTORE_TRIES:
            print(f"reskin: giving up on {state['scheme']} / {state['theme']} until the next start", flush=True)

    def _lost_record(self):
        """A record for going back, if KDE is in our colors with none on disk (it was lost or
        damaged): the user's own, last seen. Looked for once a minute, as it runs kreadconfig5."""
        if time.time() - self.lost_checked < LOST_RECORD_EVERY:
            return None
        self.lost_checked = time.time()
        cur = self._current()
        if cur is None or not self.ours(*cur):
            return None
        last = self._load(self.user_path)
        if not last or self.ours(last["scheme"], last["theme"]):
            return None
        print(f"reskin: KDE is on {cur[0]} / {cur[1]} with no record, going back to the last seen", flush=True)
        return {"scheme": last["scheme"], "theme": last["theme"], "corp": "lost"}

    def stop(self):
        """At shutdown (logout, reinstall): give the user their own colors back, so the
        login and lock screens aren't left in a corp's. No more checks after this."""
        with self.lock:
            self.stopped = True
            state = self._load()
            if state and not self._restore(state):
                print("reskin: kept the record, the next start restores it", flush=True)

    def _restore(self, state):
        own = (state["scheme"], state["theme"])
        cur = self._current()
        if cur is not None and not self.ours(*cur) and cur != own:
            os.remove(self.state_path)      # the user has picked another look themselves: leave it
            print(f"reskin: KDE is on {cur[0]} / {cur[1]} now, keeping that", flush=True)
            return True
        self._apply(state["scheme"], state["theme"])
        # the record is only dropped once KDE really has the user's theme back; otherwise
        # it stays, and the next check tries again (e.g. at login, before Plasma is up)
        if self._current() == own:
            os.remove(self.state_path)
            self.restore_tries = 0
            print(f"reskin: restored {state['scheme']} / {state['theme']}", flush=True)
            return True
        if self.restore_tries == 0:
            print(f"reskin: restoring {state['scheme']} / {state['theme']} not confirmed yet, retrying", flush=True)
        return False

    @staticmethod
    def ours(scheme, theme):
        return scheme.startswith("CyberHUD") or theme.startswith("cyberhud-")

    def _users_own(self):
        """The user's own scheme and theme: what KDE has now, unless that is one of ours
        (a record lost mid-takeover), in which case the last one seen. None if unknown."""
        cur = self._current()
        if cur is None:
            print("reskin: could not read KDE's current scheme/theme, skipping", flush=True)
            return None
        if not self.ours(*cur):
            self._save({"scheme": cur[0], "theme": cur[1]}, self.user_path)    # last known good, never deleted
            return {"scheme": cur[0], "theme": cur[1]}
        last = self._load(self.user_path)
        if last and not self.ours(last["scheme"], last["theme"]):
            return {"scheme": last["scheme"], "theme": last["theme"]}
        print(f"reskin: KDE is on {cur[0]} / {cur[1]} and the user's own is unknown, skipping", flush=True)
        return None

    def _current(self):
        """(scheme, theme) KDE has now, with KDE's defaults for unset keys; None if unreadable."""
        scheme = self._read("kdeglobals", "General", "ColorScheme")
        theme = self._read("plasmarc", "Theme", "name")
        if scheme is None or theme is None:
            return None
        return scheme or "BreezeLight", theme or "default"

    @staticmethod
    def _read(file, group, key):
        """The value ("" if unset), or None if kreadconfig5 couldn't be run."""
        try:
            r = subprocess.run(["kreadconfig5", "--file", file, "--group", group, "--key", key],
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    # Chrome and other Chromium apps draw through a Qt shim that segfaults when the colors change
    # under them (every crash dump: libqt5_shim.so, seconds before a reskin). Two things tell them:
    # the X root window, which plasma-apply-colorscheme updates through xrdb/xsetroot, and KDE's
    # GTK sync (kded's gtkconfig), whose every write to ~/.config/gtk-3.0 Chrome watches, even
    # with the same contents. So the scheme is applied with no X connection (the X side only
    # carries settings a color scheme doesn't change), and the GTK sync is paused from the first
    # switch until no Chromium app is running, as resuming it rewrites those files. GTK apps keep
    # the user's colors meanwhile; at the next login kded starts it again anyway.
    QT_SHIMS = (b"/libqt5_shim.so", b"/libqt6_shim.so")
    NO_X = {"DISPLAY": "", "XAUTHORITY": "", "WAYLAND_DISPLAY": "", "QT_QPA_PLATFORM": "offscreen"}
    GTK_RESUME_EVERY = 60   # seconds between looks for a running Chromium app while the sync is paused

    def _apply(self, scheme, theme):
        # either may answer "already set" with a non-zero exit, so success is checked by reading back
        for cmd, env in ((["plasma-apply-colorscheme", scheme], {**os.environ, **self.NO_X}),
                         (["plasma-apply-desktoptheme", theme], None)):
            try:
                subprocess.run(cmd, capture_output=True, timeout=30, env=env)
            except (OSError, subprocess.TimeoutExpired) as e:
                print(f"reskin: {cmd[0]} failed: {e!r}", flush=True)

    @staticmethod
    def _gtk_sync(on):
        """Load or unload kded's GTK sync; False if kded couldn't be asked."""
        try:
            r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.kde.kded5", "--object-path", "/kded",
                                "--method", "org.kde.kded5." + ("loadModule" if on else "unloadModule"), "gtkconfig"],
                               capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0

    def _pause_gtk(self):
        if not os.path.exists(self.gtk_path):
            open(self.gtk_path, "w").close()    # marked first, so a crash after the unload still resumes it
        if not self._gtk_sync(False):
            print("reskin: could not pause KDE's GTK sync", flush=True)

    def _resume_gtk(self):
        """Start the GTK sync again once no Chromium app is running; tried at most once a minute."""
        if not os.path.exists(self.gtk_path) or time.time() - self.gtk_tried < self.GTK_RESUME_EVERY:
            return
        self.gtk_tried = time.time()
        if self._chromium_running() or not self._gtk_sync(True):
            return
        os.remove(self.gtk_path)
        print("reskin: KDE's GTK sync resumed", flush=True)

    def _chromium_running(self):
        for p in psutil.process_iter():
            try:
                with open(f"/proc/{p.pid}/maps", "rb") as f:
                    maps = f.read()
            except OSError:
                continue
            if any(s in maps for s in self.QT_SHIMS):
                return True
        return False

    def _load(self, path=None):
        try:
            with open(path or self.state_path) as f:
                st = json.load(f)
            ok = isinstance(st, dict) and all(isinstance(st.get(k), str) and st[k] for k in ("scheme", "theme"))
            return st if ok else None
        except (OSError, ValueError):
            return None

    def _save(self, state, path=None):
        path = path or self.state_path
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)

    def _colors(self, corp, name):
        rgb = lambda h: tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))
        mix = lambda a, b, t: tuple(round(x + (y - x) * t) for x, y in zip(a, b))
        fmt = lambda c: ",".join(map(str, c))
        bg, acc, sec, hot, fg, dim = map(rgb, self.PALETTES[corp])
        win = mix(mix(bg, acc, .05), (255, 255, 255), .04)      # window chrome: the background, lifted and tinted
        view, button, alt = mix(bg, acc, .03), mix(win, acc, .06), mix(win, acc, .1)
        quiet = mix(dim, fg, .35)
        common = {"ForegroundNormal": fg, "ForegroundInactive": quiet, "ForegroundActive": acc, "ForegroundLink": sec,
                  "ForegroundVisited": hot, "ForegroundNegative": hot, "ForegroundNeutral": acc, "ForegroundPositive": sec,
                  "DecorationFocus": acc, "DecorationHover": sec}
        groups = {
            "Colors:Window": {"BackgroundNormal": win, "BackgroundAlternate": alt},
            "Colors:View": {"BackgroundNormal": view, "BackgroundAlternate": win},
            "Colors:Button": {"BackgroundNormal": button, "BackgroundAlternate": alt},
            "Colors:Header": {"BackgroundNormal": win, "BackgroundAlternate": alt},
            "Colors:Header][Inactive": {"BackgroundNormal": view, "BackgroundAlternate": win},
            "Colors:Tooltip": {"BackgroundNormal": view, "BackgroundAlternate": win},
            "Colors:Complementary": {"BackgroundNormal": view, "BackgroundAlternate": win},
            "Colors:Selection": {"BackgroundNormal": acc, "BackgroundAlternate": mix(acc, bg, .4),
                                 "ForegroundNormal": bg, "ForegroundActive": bg, "ForegroundInactive": mix(bg, acc, .3)},
        }
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str        # keys are case-sensitive
        if not cp.read(self.TEMPLATE):
            print(f"reskin: {self.TEMPLATE} missing, the scheme only has CyberHUD's own colors", flush=True)
        for group, keys in groups.items():
            if not cp.has_section(group):
                cp.add_section(group)
            for k, v in {**common, **keys}.items():
                cp[group][k] = fmt(v)
        if not cp.has_section("WM"):
            cp.add_section("WM")
        cp["WM"].update({"activeBackground": fmt(win), "activeForeground": fmt(acc), "activeBlend": fmt(acc),
                         "inactiveBackground": fmt(view), "inactiveForeground": fmt(quiet), "inactiveBlend": fmt(quiet)})
        if not cp.has_section("General"):
            cp.add_section("General")
        for k in [k for k in cp["General"] if k.startswith("Name[")]:   # the template's translated names
            del cp["General"][k]
        cp["General"].update({"ColorScheme": name, "Name": f"CyberHUD {corp.capitalize()}"})
        return cp

    def _write_files(self, corp, name):
        cp = self._colors(corp, name)
        theme_dir = os.path.join(self.data, "plasma", "desktoptheme", "cyberhud-" + corp)
        os.makedirs(theme_dir, exist_ok=True)
        os.makedirs(os.path.join(self.data, "color-schemes"), exist_ok=True)
        for path in (os.path.join(self.data, "color-schemes", name + ".colors"), os.path.join(theme_dir, "colors")):
            with open(path, "w") as f:
                cp.write(f, space_around_delimiters=False)
        # a Plasma theme with only colors falls back to Breeze for every graphic
        meta = {"KPlugin": {"Id": "cyberhud-" + corp, "Name": f"CyberHUD {corp.capitalize()}",
                            "Description": "CyberHUD corporate takeover colors", "Version": "1.0",
                            "Authors": [{"Name": "CyberHUD"}]}, "X-Plasma-API": "5.0"}
        with open(os.path.join(theme_dir, "metadata.json"), "w") as f:
            json.dump(meta, f, indent=4)


# ---------------------------------------------------------------- feeds (weather, tech news)

US_STATES = dict(x.split(":") for x in (
    "al:alabama|ak:alaska|az:arizona|ar:arkansas|ca:california|co:colorado|ct:connecticut|de:delaware|"
    "dc:district of columbia|fl:florida|ga:georgia|hi:hawaii|id:idaho|il:illinois|in:indiana|ia:iowa|ks:kansas|"
    "ky:kentucky|la:louisiana|me:maine|md:maryland|ma:massachusetts|mi:michigan|mn:minnesota|ms:mississippi|"
    "mo:missouri|mt:montana|ne:nebraska|nv:nevada|nh:new hampshire|nj:new jersey|nm:new mexico|ny:new york|"
    "nc:north carolina|nd:north dakota|oh:ohio|ok:oklahoma|or:oregon|pa:pennsylvania|ri:rhode island|"
    "sc:south carolina|sd:south dakota|tn:tennessee|tx:texas|ut:utah|vt:vermont|va:virginia|wa:washington|"
    "wv:west virginia|wi:wisconsin|wy:wyoming").split("|"))

NEWS_SOURCES = {
    "THE VERGE": "https://www.theverge.com/rss/index.xml",
    "ARS TECHNICA": "https://feeds.arstechnica.com/arstechnica/technology-lab",
    "TOM'S HARDWARE": "https://www.tomshardware.com/feeds/all",
    "THE REGISTER": "https://www.theregister.com/headlines.atom",
    "PHORONIX": "https://www.phoronix.com/rss.php",
    "HACKER NEWS": "https://hnrss.org/frontpage?points=150",
}
# shopping posts and product reviews, which aren't news
NOT_NEWS = re.compile(r"best price|\bdiscount|black friday|cyber monday|prime day|\bdeals?\b|\blowest\b|% off|\bon sale\b|\breview\b", re.I)


def http_get(url):
    """The body of a public page, and nothing about this machine in the request but a generic agent."""
    if not url.startswith("https://"):
        raise ValueError("only https:// addresses are fetched")
    req = urllib.request.Request(url, headers={"User-Agent": "feed-reader/1.0", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read(FEED_MAX + 1)
        if r.headers.get("Content-Encoding") == "gzip":
            body = zlib.decompressobj(31).decompress(body, FEED_MAX + 1)
    if len(body) > FEED_MAX:
        raise ValueError("answer too large")
    return body


def parse_feed(raw, limit=12):
    """(title, time) of the first entries of an RSS or Atom feed."""
    if b"<!ENTITY" in raw:      # no real feed has these; they can be made to expand without end
        raise ValueError("feed defines entities")
    out = []
    for item in ElementTree.fromstring(raw).iter():
        if item.tag.rpartition("}")[2] not in ("item", "entry"):
            continue
        d = {c.tag.rpartition("}")[2]: c.text or "" for c in item}
        title = html.unescape(re.sub(r"</?\w[^>]*>", "", html.unescape(d.get("title", ""))))
        title = " ".join("".join(c if c.isprintable() else " " for c in title).split())[:200]
        when = (d.get("pubDate") or d.get("published") or d.get("updated") or "").strip()
        try:
            try:
                at = parsedate_to_datetime(when)
            except (TypeError, ValueError):
                at = datetime.fromisoformat(when.replace("Z", "+00:00"))
            at = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            continue
        if title and not NOT_NEWS.search(title):
            out.append((title, int(at)))
        if len(out) >= limit:
            break
    return out


def mix_news(by_source, now, per_source=4, limit=24):
    """Newest first, without the same source twice running while there is another one."""
    rows = [(src, t, min(at, int(now))) for src, items in by_source.items() for t, at in items]
    fresh = [r for r in rows if now - r[2] < 3 * 86400]
    rows = sorted(fresh if len(fresh) >= 5 else rows, key=lambda r: -r[2])
    count, left, seen = {}, [], set()
    for r in rows:
        if count.get(r[0], 0) < per_source and r[1].casefold() not in seen:
            count[r[0]] = count.get(r[0], 0) + 1
            seen.add(r[1].casefold())
            left.append(r)
    out = []
    while left and len(out) < limit:
        out.append(left.pop(next((i for i, r in enumerate(left) if not out or r[0] != out[-1][0]), 0)))
    return [list(r) for r in out]


class Feeds:
    """The weather and the news, fetched on their own thread now and then. The last good answer is
    kept (on disk too) with the time it is from, so the page can go on showing it with no internet."""

    def __init__(self, locker, get=http_get, start=True):
        self.locker, self.get = locker, get
        self.path = os.path.join(STATE_DIR, "feeds.json")
        self.config, self.config_sig = {}, None
        self.by_source = {}
        self.due = {"news": 0, "weather": 0}
        self.wait = {}
        self.missing = []       # news sources that didn't answer last time, to ask once more
        self.state = {"news": [], "news_at": None, "weather": None, "note": None, "key": None, "place": None}
        try:
            with open(self.path) as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                self.state.update({k: saved[k] for k in self.state if k in saved})
                by = saved.get("by_source")
                self.by_source = by if isinstance(by, dict) else {}
                self.due["news"] = (self.state["news_at"] or 0) + NEWS_EVERY
                self.due["weather"] = ((self.state["weather"] or {}).get("at") or 0) + WEATHER_EVERY
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self._publish()
        if start:
            threading.Thread(target=self._run, daemon=True).start()

    def _publish(self):
        self.body = json.dumps({k: self.state[k] for k in ("news", "news_at", "weather", "note")},
                               separators=(",", ":")).encode()

    def _save(self):
        self._publish()
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w") as f:
                json.dump({**self.state, "by_source": self.by_source}, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            print(f"feeds: not saved: {e}", flush=True)

    def _read_config(self):
        """Picks up an edited config file without a restart."""
        try:
            st = os.stat(CONFIG_FILE)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = ()
        if sig == self.config_sig:
            return
        self.config_sig, bad = sig, False
        cfg = {}
        if sig:
            try:
                with open(CONFIG_FILE) as f:
                    cfg = json.load(f)
                if not isinstance(cfg, dict):
                    raise ValueError("not a JSON object")
            except (OSError, ValueError) as e:
                print(f"feeds: {CONFIG_FILE}: {e}", flush=True)
                cfg, bad = {}, True
        self.config = cfg
        town = cfg.get("town")
        town = " ".join(town.split()) if isinstance(town, str) else ""
        units = "metric" if cfg.get("units") == "metric" else "us"
        key = f"{town}|{units}" if town else None
        if key != self.state["key"]:
            self.state.update(key=key, place=None, weather=None)
            self.due["weather"] = 0
            self.wait.pop("weather", None)
        self.town, self.units = town, units
        if not town:
            self.state["note"] = "CONFIG UNREADABLE" if bad else "NO TOWN SET"
        elif not self.state["weather"]:
            self.state["note"] = "FETCHING"
        self._save()

    def step(self, now):
        self._read_config()
        if self.locker.locked:      # nobody is looking
            return
        for kind, every, fetch in (("news", NEWS_EVERY, self._news), ("weather", WEATHER_EVERY, self._weather)):
            if kind == "weather" and not self.town:
                continue
            if now < self.due[kind] <= now + every:     # further off than that: the clock was set back
                continue
            try:
                fetch(now)
                self.due[kind] = now + (NEWS_RETRY if kind == "news" and self.missing else every)
                self.wait.pop(kind, None)
            except Exception as e:  # no network, a changed format ...: the last good answer stays
                self.wait[kind] = wait = min(self.wait.get(kind, FEED_RETRY / 2) * 2, every)
                self.due[kind] = now + wait
                if kind == "weather" and not self.state["weather"]:
                    self.state["note"] = "TOWN NOT FOUND" if isinstance(e, LookupError) else "NO CONNECTION"
                print(f"feeds: {kind} failed, next try in {wait:.0f}s: {type(e).__name__}: {e}", flush=True)
            self._save()

    def _news(self, now):
        sources = self.config.get("news")
        if not isinstance(sources, dict) or not sources:
            sources = NEWS_SOURCES
        again = [n for n in self.missing if n in sources]
        got, errors, failed = {}, [], []
        for name, url in sources.items():
            if again and name not in again:
                got[name] = self.by_source.get(name, [])
                continue
            try:
                got[name] = parse_feed(self.get(str(url)))
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}")
                failed.append(name)
                if name in self.by_source:
                    got[name] = self.by_source[name]
        if len(errors) == len(sources):
            raise OSError("no source answered (" + ", ".join(errors) + ")")
        if errors:
            print("feeds: news without " + ", ".join(errors), flush=True)
        self.missing = [] if again else failed      # only once, then they wait for the next round
        self.by_source = got
        self.state.update(news=mix_news(got, now), news_at=int(now))

    def _find_town(self):
        name, *rest = [p.strip().casefold() for p in self.town.split(",")]
        found = json.loads(self.get("https://geocoding-api.open-meteo.com/v1/search?"
                                    + urlencode({"name": name, "count": 20, "language": "en"}))).get("results") or []
        for p in found:
            known = {str(p.get(k) or "").casefold() for k in ("admin1", "admin2", "country", "country_code")}
            if all(r in known or (US_STATES.get(r) in known and p.get("country_code") == "US") for r in rest if r):
                # about 10 km: plenty for a forecast, and no more than that needs to leave the house
                return {"name": p["name"], "lat": round(p["latitude"], 1), "lon": round(p["longitude"], 1)}
        raise LookupError("no such town, try \"Town, State\" or \"Town, Country\"")

    def _weather(self, now):
        if not self.state["place"]:
            self.state["place"] = self._find_town()
        place = self.state["place"]
        q = {"latitude": place["lat"], "longitude": place["lon"], "timezone": "auto", "timeformat": "unixtime",
             "forecast_days": 2, "forecast_hours": 30,
             "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
             "hourly": "temperature_2m,precipitation_probability",
             "daily": "temperature_2m_max,temperature_2m_min,sunrise,sunset"}
        if self.units == "us":
            q.update(temperature_unit="fahrenheit", wind_speed_unit="mph")
        d = json.loads(self.get("https://api.open-meteo.com/v1/forecast?" + urlencode(q)))
        c, h, day = d["current"], d["hourly"], d["daily"]
        self.state["weather"] = {
            "at": int(now), "place": place["name"], "units": self.units, "code": int(c["weather_code"]),
            "temp": c["temperature_2m"], "feels": c["apparent_temperature"], "hum": c["relative_humidity_2m"],
            "wind": c["wind_speed_10m"], "hi": day["temperature_2m_max"][0], "lo": day["temperature_2m_min"][0],
            "sun": [list(x) for x in zip(day["sunrise"], day["sunset"])],
            "hours": [list(x) for x in zip(h["time"], h["temperature_2m"], h["precipitation_probability"])],
        }
        self.state["note"] = None

    def _run(self):
        while True:
            try:
                self.step(time.time())
            except Exception as e:
                print(f"feeds: {e!r}", flush=True)
            time.sleep(5)


# ---------------------------------------------------------------- media (MPRIS)

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"


class MediaWatcher:
    """Now-playing info from MPRIS media players (Spotify, VLC, browsers, ...) on the
    session bus. Polled on its own thread with short call timeouts, so a player that
    stops answering can't stall the stats."""

    def __init__(self, locker):
        self.info = None
        self.locker = locker
        self.current = None     # bus name being shown; kept while it stays active
        self.idents = {}        # bus name -> player Identity ("Spotify", "Mozilla Firefox", ...)
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            print("media: PyGObject not available, now playing disabled", flush=True)
            return
        self.Gio, self.GLib = Gio, GLib
        threading.Thread(target=self._run, daemon=True).start()

    def _call(self, dest, path, iface, method, args=None):
        return self.bus.call_sync(dest, path, iface, method, args, None,
                                  self.Gio.DBusCallFlags.NONE, 500, None).unpack()[0]

    def _props(self, name, iface, prop=None):
        V = self.GLib.Variant
        if prop:
            return self._call(name, MPRIS_PATH, "org.freedesktop.DBus.Properties", "Get", V("(ss)", (iface, prop)))
        return self._call(name, MPRIS_PATH, "org.freedesktop.DBus.Properties", "GetAll", V("(s)", (iface,)))

    def _players(self):
        names = self._call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ListNames")
        found, idents = {}, {}
        for name in names:
            if not name.startswith(MPRIS_PREFIX):
                continue
            try:
                found[name] = self._props(name, "org.mpris.MediaPlayer2.Player")
            except self.GLib.Error:
                continue
            idents[name] = self.idents.get(name)
            if idents[name] is None:
                try:
                    idents[name] = self._props(name, "org.mpris.MediaPlayer2", "Identity")
                except self.GLib.Error:
                    idents[name] = name[len(MPRIS_PREFIX):].split(".")[0]
        self.idents = idents
        return found

    def _pick(self, players):
        """A playing player beats a paused one; the one already shown wins ties, so
        two open players don't make the display flip back and forth."""
        titled = [n for n, p in players.items() if p.get("Metadata", {}).get("xesam:title")]
        for want in ("Playing", "Paused"):
            if self.current in titled and players[self.current].get("PlaybackStatus") == want:
                return self.current
            for n in titled:
                if players[n].get("PlaybackStatus") == want:
                    return n
        return None

    def _info(self, name, p):
        md = p.get("Metadata", {})
        artist = md.get("xesam:artist") or []
        if isinstance(artist, str):
            artist = [artist]
        length = md.get("mpris:length")
        pos = p.get("Position")
        return {
            "player": self.idents.get(name) or "",
            "status": p.get("PlaybackStatus"),
            "title": md.get("xesam:title", ""),
            "artist": ", ".join(artist),
            "album": md.get("xesam:album", ""),
            "length": length / 1e6 if isinstance(length, int) and length > 0 else None,   # s
            "position": pos / 1e6 if isinstance(pos, int) and pos >= 0 else None,         # s, at `at`
            "rate": p.get("Rate", 1.0),
            "at": time.time(),
        }

    def _run(self):
        while True:
            try:
                self.bus = self.Gio.bus_get_sync(self.Gio.BusType.SESSION, None)
                while True:
                    if not self.locker.locked:
                        players = self._players()
                        self.current = self._pick(players)
                        self.info = self._info(self.current, players[self.current]) if self.current else None
                    time.sleep(MEDIA_EVERY)
            except Exception as e:  # bus went away; reconnect
                print(f"media watcher failed: {e!r}", flush=True)
                self.info = None
            time.sleep(10)


# ---------------------------------------------------------------- collector

def default_iface():
    """Interface that carries the default route, from /proc/net/route."""
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if parts[1] == "00000000" and int(parts[3], 16) & 2:
                    return parts[0]
    except OSError:
        pass
    return None


def physical_disks():
    """Whole block devices backed by real hardware (sda, nvme0n1, ...)."""
    return {d for d in os.listdir("/sys/block") if os.path.exists(f"/sys/block/{d}/device")}


def cifs_bytes():
    """Total bytes read/written over all CIFS shares since mount."""
    rd = wr = 0
    try:
        with open("/proc/fs/cifs/Stats") as f:
            for m in re.finditer(r"Bytes read:\s*(\d+)\s+Bytes written:\s*(\d+)", f.read()):
                rd += int(m.group(1))
                wr += int(m.group(2))
    except OSError:
        return None
    return rd, wr


def mounted(path="/proc/self/mounts"):
    """(device, mount point, filesystem) of everything mounted. Not psutil.disk_partitions(): it
    reads this file without letting go of Python's lock, so whenever the kernel is slow to answer
    (a busy or hung NAS) every thread of the backend stood still with it."""
    unescape = lambda f: os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8) & 255]), f))
    with open(path, "rb") as f:
        rows = [line.split() for line in f.read().splitlines()]
    return [tuple(map(unescape, r[:3])) for r in rows if len(r) >= 3]


def find_temp_inputs():
    """Locate the CPU package and NVMe temperature files under /sys/class/hwmon once."""
    found = {}
    base = "/sys/class/hwmon"
    try:
        chips = sorted(os.listdir(base))
    except OSError:     # no hwmon (some VMs/containers): temperatures just show "--"
        return found
    for h in chips:
        try:
            with open(f"{base}/{h}/name") as f:
                chip = f.read().strip()
        except OSError:
            continue
        if chip in ("coretemp", "k10temp", "zenpower") and "cpu" not in found:
            inputs = sorted(n for n in os.listdir(f"{base}/{h}") if re.fullmatch(r"temp\d+_input", n))
            pick = inputs[0] if inputs else None
            for n in inputs:    # prefer the package / Tctl sensor
                try:
                    with open(f"{base}/{h}/{n.replace('_input', '_label')}") as f:
                        if f.read().startswith(("Package", "Tctl", "Tdie")):
                            pick = n
                            break
                except OSError:
                    pass
            if pick:
                found["cpu"] = f"{base}/{h}/{pick}"
        elif chip == "nvme" and "nvme" not in found and os.path.exists(f"{base}/{h}/temp1_input"):
            found["nvme"] = f"{base}/{h}/temp1_input"
    return found


def read_temp(path):
    if not path:
        return None
    try:
        with open(path) as f:
            return int(f.read()) / 1000
    except (OSError, ValueError):
        return None


def threads_summary(pid):
    """How a process's threads stand, to tell a blocked one from a busy one: its main thread's
    state and what it waits on, and how many threads are running (R) or stuck in the kernel (D)."""
    states = []
    for tid in os.listdir(f"/proc/{pid}/task"):
        try:
            with open(f"/proc/{pid}/task/{tid}/stat", "rb") as f:
                raw = f.read()
            states.append(raw[raw.rfind(b")") + 2:raw.rfind(b")") + 3].decode())
        except OSError:
            pass
    with open(f"/proc/{pid}/stat", "rb") as f:
        raw = f.read()
    main = raw[raw.rfind(b")") + 2:raw.rfind(b")") + 3].decode()
    with open(f"/proc/{pid}/wchan") as f:
        wchan = f.read().strip()
    return f"main={main}/{wchan} threads={len(states)} R={states.count('R')} D={states.count('D')}"


def wallpaper_label(cmdline):
    """What a raw /proc/<pid>/cmdline is to the wallpaper, or None. Chromium's processes rewrite
    theirs into one string with spaces, so arguments aren't always split by NULs."""
    exe = cmdline.split(b"\0")[0].split(b" ")[0]
    if exe.endswith(b"/plasmashell"):
        return "plasmashell"
    if exe.endswith(b"/QtWebEngineProcess") and b"--type=renderer" in cmdline:
        return "renderer"
    return None


def wallpaper_processes():
    """(label, pid) of plasmashell, which also runs the page's GPU work, and the page's renderers."""
    found = []
    for pid in psutil.pids():
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                label = wallpaper_label(f.read())
        except OSError:
            continue
        if label:
            found.append((label, pid))
    return found


def apparmor_enabled():
    try:
        with open("/sys/module/apparmor/parameters/enabled") as f:
            return f.read().strip() == "Y"
    except OSError:
        return False



def trace_sample(d):
    """The part of a stats sample that the page's traces show, in the same shape, for /api/history."""
    cpu, mem, gpu = d["cpu"], d["mem"], d["gpu"]
    return {
        "ts": d["ts"],
        "cpu": {"total": cpu["total"], "per": cpu["per"], "freq": cpu["freq"], "temp": cpu["temp"],
                "load": cpu["load"][:1], "threads": cpu["threads"]},
        "mem": {"used": mem["used"], "total": mem["total"]},
        "io": {"read": int(d["io"]["read"]), "write": int(d["io"]["write"])},
        "net": {"down": int(d["net"]["down"]), "up": int(d["net"]["up"])},
        "gpu": gpu and {k: gpu.get(k) for k in ("util", "temp", "fan", "power", "power_limit",
                                                "mem_used", "mem_total")},
    }


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.snapshot = b"{}"
        self.last_poll = None   # monotonic time the wallpaper (not a browser tab) last fetched the stats
        self.history = deque(maxlen=HISTORY_LEN)
        self.locker = LockWatcher()
        self.media = MediaWatcher(self.locker)
        self.feeds = Feeds(self.locker)
        self.schedule = Schedule(os.path.join(STATE_DIR, "schedule.json"))
        self.fullscreen = FullscreenWatcher(self.locker, on_desktop=self.schedule.desktop_shown)
        self.reskin = Reskin(self.schedule)
        try:    # open pages reload themselves when this changes (i.e. after a reinstall)
            self.page_version = int(os.path.getmtime(os.path.join(WEB_DIR, "index.html")))
        except OSError:
            self.page_version = None
        self.host = socket.gethostname()
        self.user = getpass.getuser()
        self.threads = psutil.cpu_count(logical=True)
        self.cores = psutil.cpu_count(logical=False)
        self.model = self._cpu_model()
        self.disks = physical_disks()
        self.temp_files = find_temp_inputs()
        self.clk = os.sysconf("SC_CLK_TCK")
        self.page = os.sysconf("SC_PAGE_SIZE")
        self.proc_prev = {}     # pid -> (start time, cpu ticks)
        self.proc_t = time.monotonic()
        try:
            self.gpu = NvidiaGPU()
        except OSError:
            self.gpu = None
        self.gpu_info = (0.0, None)     # (monotonic time, last sample)
        if self.gpu:    # off the main loop: a hung driver call must not stall the other stats
            threading.Thread(target=self._gpu_loop, daemon=True).start()

        self.iface = default_iface()
        self.net0 = self._net_counters()
        self.net_prev = self.net0
        self.io_prev = self._io_counters()
        self.cifs_prev = cifs_bytes()
        self.t_prev = time.monotonic()

        self.mounts = []        # filled by the usage thread
        self._usage_busy = set()
        self.procs = {"cpu": [], "mem": []}
        self.tick = 0

        psutil.cpu_percent(percpu=True)   # prime the deltas
        psutil.cpu_percent()
        self._scan_procs()
        self._refresh_usage()
        threading.Thread(target=self._usage_loop, daemon=True).start()

    @staticmethod
    def _cpu_model():
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("model name"):
                        name = line.split(":", 1)[1].strip()
                        return re.sub(r"\(R\)|\(TM\)|CPU|@.*", "", name).replace("Intel Core", "").strip()
        except OSError:
            pass
        return "CPU"

    def _net_counters(self):
        if not self.iface:
            return None
        return psutil.net_io_counters(pernic=True).get(self.iface)

    def _io_counters(self):
        per = psutil.disk_io_counters(perdisk=True) or {}
        rd = sum(c.read_bytes for d, c in per.items() if d in self.disks)
        wr = sum(c.write_bytes for d, c in per.items() if d in self.disks)
        return rd, wr

    # -- filesystem usage (runs off the main loop: a hung NAS must not stall stats)

    def _refresh_usage(self):
        wanted = []
        for dev, mount, fs in mounted():
            if mount.startswith(("/snap", "/boot", "/var/lib/docker")):
                continue
            if fs in NET_FS or fs in LOCAL_FS:
                wanted.append((mount, dev, fs, fs in NET_FS))
        wanted.sort(key=lambda m: (m[0] != "/", m[3], m[0]))
        known = {m["mount"]: m for m in self.mounts}
        result = []
        for mount, dev, fs, is_net in wanted:
            entry = known.get(mount) or {"mount": mount, "device": dev, "fs": fs, "net": is_net,
                                         "total": None, "used": None, "pct": None, "ok": False}
            result.append(entry)
            if mount in self._usage_busy:
                continue    # previous statvfs still hanging
            self._usage_busy.add(mount)
            t = threading.Thread(target=self._stat_mount, args=(entry,), daemon=True)
            t.start()
            t.join(timeout=2)
            if t.is_alive():
                entry["ok"] = False
        self.mounts = result

    def _usage_loop(self):
        while True:
            time.sleep(DISK_EVERY * TICK)
            try:
                self._refresh_usage()
            except Exception as e:
                print(f"usage refresh failed: {e!r}", flush=True)

    def _stat_mount(self, entry):
        try:
            u = psutil.disk_usage(entry["mount"])
            entry.update(total=u.total, used=u.used, pct=u.percent, ok=True)
        except OSError:
            entry["ok"] = False
        finally:
            self._usage_busy.discard(entry["mount"])

    def _gpu_loop(self):
        while True:
            try:
                self.gpu_info = (time.monotonic(), self.gpu.sample())
            except OSError:
                self.gpu_info = (time.monotonic(), None)
            time.sleep(TICK)

    # -- processes

    def _scan_procs(self):
        """Top processes from a single read of /proc/<pid>/stat each (much cheaper than psutil here)."""
        now = time.monotonic()
        dt = max(now - self.proc_t, 1e-3)
        self.proc_t = now
        prev, cur, rows = self.proc_prev, {}, []
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    raw = f.read()
                l, r = raw.find(b"("), raw.rfind(b")")
                name = raw[l + 1:r].decode(errors="replace")
                fields = raw[r + 2:].split()
                ticks = int(fields[11]) + int(fields[12])       # utime + stime
                start = fields[19]                              # starttime, guards against PID reuse
                rss = int(fields[21]) * self.page
            except (OSError, IndexError, ValueError):
                continue
            ipid = int(pid)
            cur[ipid] = (start, ticks)
            old = prev.get(ipid)
            cpu = 0.0
            if old and old[0] == start:
                cpu = (ticks - old[1]) / self.clk / dt * 100 / self.threads
            rows.append((name, ipid, cpu, rss))
        self.proc_prev = cur
        top_cpu = sorted(rows, key=lambda r: r[2], reverse=True)[:5]
        top_mem = sorted(rows, key=lambda r: r[3], reverse=True)[:5]
        self.procs = {
            "cpu": [{"name": n, "pid": pid, "pct": round(c, 1)} for n, pid, c, _ in top_cpu],
            "mem": [{"name": n, "pid": pid, "rss": r} for n, pid, _, r in top_mem],
        }

    # -- main sample

    def sample(self):
        now = time.monotonic()
        dt = max(now - self.t_prev, 1e-3)
        self.t_prev = now
        self.tick += 1

        per = psutil.cpu_percent(percpu=True)
        total = psutil.cpu_percent()
        freq = psutil.cpu_freq()
        cpu_temp = read_temp(self.temp_files.get("cpu"))
        nvme_temp = read_temp(self.temp_files.get("nvme"))

        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()

        if self.tick % 30 == 0 or not self.iface:
            iface = default_iface()
            if iface != self.iface:
                self.iface = iface
                self.net0 = self.net_prev = self._net_counters()
        cur = self._net_counters()
        down = up = 0.0
        if cur and self.net_prev:
            down = max(cur.bytes_recv - self.net_prev.bytes_recv, 0) / dt
            up = max(cur.bytes_sent - self.net_prev.bytes_sent, 0) / dt
        self.net_prev = cur
        ip = None
        for a in psutil.net_if_addrs().get(self.iface or "", []):
            if a.family == socket.AF_INET:
                ip = a.address

        io = self._io_counters()
        rd = max(io[0] - self.io_prev[0], 0) / dt
        wr = max(io[1] - self.io_prev[1], 0) / dt
        self.io_prev = io

        nas = cifs_bytes()
        nas_rd = nas_wr = 0.0
        if nas and self.cifs_prev:
            nas_rd = max(nas[0] - self.cifs_prev[0], 0) / dt
            nas_wr = max(nas[1] - self.cifs_prev[1], 0) / dt
        self.cifs_prev = nas

        if self.tick % PROC_EVERY == 0:
            self._scan_procs()

        at, gpu = self.gpu_info
        if now - at > GPU_STALE:    # the GPU thread is stuck (or hasn't sampled yet)
            gpu = {"name": self.gpu.name} if self.gpu else None

        load = os.getloadavg()
        data = {
            "ts": time.time(),
            "page": self.page_version,
            "host": self.host,
            "user": self.user,
            "uptime": time.time() - psutil.boot_time(),
            "locked": self.locker.locked,
            "fullscreen": self.fullscreen.active,
            "ice": apparmor_enabled(),
            "cpu": {
                "model": self.model, "cores": self.cores, "threads": self.threads,
                "total": total, "per": per,
                "freq": round(freq.current / 1000, 2) if freq else None,
                "temp": cpu_temp, "load": [round(x, 2) for x in load],
            },
            "mem": {
                "total": vm.total, "used": vm.total - vm.available, "pct": vm.percent,
                "swap_total": sw.total, "swap_used": sw.used, "swap_pct": sw.percent,
            },
            "disks": [dict(m, **({"rd": nas_rd, "wr": nas_wr} if m["fs"] in ("cifs", "smb3") else {}))
                      for m in self.mounts],
            "io": {"read": rd, "write": wr, "nvme_temp": nvme_temp},
            "net": {
                "iface": self.iface, "ip": ip, "down": down, "up": up,
                "total_down": (cur.bytes_recv - self.net0.bytes_recv) if cur and self.net0 else 0,
                "total_up": (cur.bytes_sent - self.net0.bytes_sent) if cur and self.net0 else 0,
            },
            "gpu": gpu,
            "procs": self.procs,
            "media": self.media.info,
            "schedule": self.schedule.get(),
        }
        self.history.append(trace_sample(data))
        body = json.dumps(data, separators=(",", ":")).encode()
        with self.lock:
            self.snapshot = body

    def watchdog_report(self):
        """What the wallpaper's watchdog can't see for itself when it finds the page unwell, as
        its "hung" only means no answer: did the page still poll, was the monitor on, and were
        the processes blocked? With several screens the poll is that of whichever one was last."""
        poll = f"{time.monotonic() - self.last_poll:.0f}s ago" if self.last_poll else "never"
        try:
            monitor = re.search(r"Monitor is (\w+)", self.fullscreen._x("xset", "q"))
            monitor = monitor.group(1) if monitor else "?"
        except (OSError, subprocess.SubprocessError):
            monitor = "?"
        parts = []
        for label, pid in wallpaper_processes():
            try:
                parts.append(f"{label} {pid} {threads_summary(pid)}")
            except OSError:
                parts.append(f"{label} {pid} gone")
        print(f"watchdog diag: last wallpaper poll {poll}, locked={self.locker.locked}, monitor={monitor}, "
              + ("; ".join(parts) or "no processes found"), flush=True)

    def run(self):
        next_t = time.monotonic()
        while True:
            try:
                self.sample()
            except Exception as e:  # keep serving the last good snapshot
                print(f"sample failed: {e!r}", flush=True)
            next_t += TICK
            time.sleep(max(next_t - time.monotonic(), 0.05))


# ---------------------------------------------------------------- HTTP

class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    collector = None
    POST_ONLY = ("/api/event", "/api/schedule", "/api/takeover", "/api/chase")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def _host_ok(self):
        # Reject DNS-rebinding style requests from web pages that resolve to 127.0.0.1.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def end_headers(self):
        # Page and fonts: always revalidate (cheap, via Last-Modified), so a reinstall is
        # picked up on the next load instead of a cached copy.
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _json(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            self.send_error(403)
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/stats":
            if "from=wallpaper" in self.path.partition("?")[2].split("&"):
                self.collector.last_poll = time.monotonic()
            with self.collector.lock:
                body = self.collector.snapshot
            self._json(body)
        elif path == "/api/history":
            self._json(json.dumps(list(self.collector.history), separators=(",", ":")).encode())
        elif path == "/api/feeds":
            self._json(self.collector.feeds.body)
        elif path == "/api/lock":
            self._json(b'{"locked":true}' if self.collector.locker.locked else b'{"locked":false}')
        elif path in self.POST_ONLY:
            self.send_error(405)
        else:
            super().do_GET()

    def do_POST(self):
        # Only the dashboard itself may change state, as a due corp event or a takeover reskins
        # KDE: a POST from any other page carries that page's Origin, which a GET needn't.
        origin = self.headers.get("Origin")
        if not self._host_ok() or (origin is not None and origin not in (
                f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")):
            self.send_error(403)
            return
        if self.headers.get("Content-Length", "0") != "0":   # parameters go in the query string
            self.send_error(400)
            return
        path = self.path.split("?", 1)[0]
        q = parse_qs(self.path.partition("?")[2])
        if path == "/api/event":
            # the page's event log, so `journalctl --user -u cyberhud` shows what ran and why not;
            # only short lowercase words are printed, nothing else from the request
            words = [re.sub(r"[^a-z]", "", (q.get(k) or [""])[0])[:16] for k in ("kind", "name", "state", "why")]
            print("event:", " ".join(w for w in words if w), flush=True)
            if words[2] == "start":
                self.collector.schedule.ran(words[0])
            if words[0] == "watchdog":
                self.collector.watchdog_report()
            self._json(b"{}")
        elif path == "/api/schedule":
            try:
                ok = self.collector.schedule.set((q.get("kind") or [""])[0], float((q.get("at") or [""])[0]))
            except ValueError:
                ok = False
            self._json(b'{"ok":true}' if ok else b'{"ok":false}')
        elif path == "/api/takeover":
            try:
                ok = self.collector.schedule.set_takeover((q.get("corp") or [""])[0], float((q.get("until") or [""])[0]))
            except ValueError:
                ok = False
            self._json(b'{"ok":true}' if ok else b'{"ok":false}')
        elif path == "/api/chase":
            try:
                ok = self.collector.schedule.set_chase(float((q.get("start") or [""])[0]), float((q.get("until") or [""])[0]))
            except ValueError:
                ok = False
            self._json(b'{"ok":true}' if ok else b'{"ok":false}')
        else:
            self.send_error(404)

    def do_HEAD(self):
        self.send_error(405)

    def list_directory(self, path):
        self.send_error(404)
        return None

    def log_message(self, fmt, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """A page that gave up waiting (it does after 8 s) or was closed isn't worth a traceback."""
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


def main():
    # take the port first: if it's busy, fail fast instead of starting the collector's threads
    try:
        server = Server((HOST, PORT), Handler)
    except OSError as e:
        print(f"cannot listen on {HOST}:{PORT}: {e}", flush=True)
        sys.exit(1)
    collector = Collector()
    Handler.collector = collector
    threading.Thread(target=collector.run, daemon=True).start()
    print(f"CyberHUD backend on http://{HOST}:{PORT}/ serving {WEB_DIR}", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # systemd's stop: unwind, so the finally runs
    try:
        server.serve_forever()
    finally:
        collector.reskin.stop()


if __name__ == "__main__":
    main()
