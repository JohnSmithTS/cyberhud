# CyberHUD

A live cyberpunk system-monitor wallpaper for KDE Plasma 5 (built and tested on X11).

![The dashboard](docs/images/dashboard.jpg)

Every number and trace is live: CPU threads, GPU, memory, disks, network, weather, tech news and
what's playing. The rain falls harder as the machine works. And now and then, something gets in.

## Gallery

All pictures use the page's built-in demo data.

### Corporate takeovers

Once a day a corp seizes the HUD panel by panel and runs the machine from its own control room for
25 minutes. The set pieces are for show; the readings are real.

![A takeover, from the first seized panel to the control room](docs/images/takeover.gif)

#### Arasaka

*Counterintelligence.* Every CPU thread is a channel under watch, and the busiest processes have files.

| ![Arasaka control room](docs/images/arasaka.jpg) | ![Arasaka: a full sweep](docs/images/set-arasaka.jpg) |
|---|---|
| The control room | Set piece: a full sweep |

#### Militech

*Fire control.* The threads are terrain in contour lines, with processes as tracks flying over it.

| ![Militech control room](docs/images/militech.jpg) | ![Militech: a fire mission](docs/images/set-militech.jpg) |
|---|---|
| The control room | Set piece: a fire mission |

#### Shinra

*Mako Reactor No. 1.* Thread activity wells up in the core, the GPU drives the beam, and the lamps light when something is really high.

| ![Shinra control room](docs/images/shinra.jpg) | ![Shinra: a mako surge](docs/images/set-shinra.jpg) |
|---|---|
| The control room | Set piece: a mako surge |

#### Weyland-Yutani

*The ship's bridge.* CPU and GPU load steer the descent, while MU-TH-UR asks its own questions and answers with real readings.

| ![Weyland-Yutani control room](docs/images/weyland.jpg) | ![Weyland-Yutani: turbulence](docs/images/set-weyland.jpg) |
|---|---|
| The control room | Set piece: turbulence |

#### Tessier-Ashpool

*The matrix.* Threads, processes and disks stand as a city of light, with the GPU as the spindle overhead.

| ![Tessier-Ashpool control room](docs/images/tessier.jpg) | ![Tessier-Ashpool: a wall of ICE](docs/images/set-tessier.jpg) |
|---|---|
| The control room | Set piece: a wall of ICE |

### Getaway

Every few days: a 30-minute car chase through the city, with the NCPD behind you.

![The getaway chase, from the driver's seat](docs/images/getaway.jpg)

### Red alert

When something is really wrong (heat, a full disk, a lost network share), the whole HUD turns red.

![The HUD in red alert](docs/images/red-alert.jpg)

## How it's built

```
backend/cyberhud_server.py   stats collector + HTTP server on 127.0.0.1:47800
web/index.html               the dashboard (HTML/CSS/JS in one file)
web/fonts/                   Orbitron + VT323, bundled (SIL OFL)
plasma/com.rxdread.cyberhud  Plasma wallpaper plugin (WebEngineView -> the dashboard)
docs/images/                 the pictures above
tests/                       unit tests (they never touch the real KDE session)
install.sh / uninstall.sh
```

The backend runs as a `systemd --user` service (`cyberhud.service`), samples once per
second and serves the page and its API:

| Endpoint | Purpose |
|---|---|
| `GET /api/stats` | the latest snapshot (JSON) |
| `GET /api/history` | recent samples, to pre-fill the traces |
| `GET /api/feeds` | the weather and the tech headlines |
| `GET /api/lock` | whether the screen is locked, for the watchdog |
| `POST /api/event` | the page reports an event (logged) |
| `POST /api/schedule` | the page sets when an event is next due (kept on disk) |
| `POST /api/takeover` | the page sets the corp in charge, and until when (kept on disk) |

It only listens on 127.0.0.1 and rejects requests whose `Host` isn't localhost. Anything that
changes state is POST-only and rejects any other site's `Origin`, so a web page you visit can't
schedule a takeover.

## Requirements

KDE Plasma 5 on X11, `python3-psutil`, `qml-module-qtwebengine`, `qdbus-qt5` and `curl`.
`install.sh` stops if one of these is missing. It only warns about the rest, as each just costs
a feature: `python3-gi` (now playing), `x11-utils` (fullscreen detection), `x11-xserver-utils`
(the monitor state in the watchdog's log), and `gdbus` and `dbus-monitor` (lock state).

## Install / remove

```sh
./install.sh      # saves your current wallpaper, installs everything, switches the wallpaper
./uninstall.sh    # restores the saved wallpaper and removes the installed files
```

Installed copies live in `~/.local/share/cyberhud/`. Edit the files in this folder, then
re-run `./install.sh` to apply (it upgrades in place and keeps your original wallpaper saved).
Changes to `main.qml` also need a restart of Plasma:
`systemctl --user restart plasma-plasmashell`.

`uninstall.sh` only restores desktops still showing CyberHUD, so a wallpaper you have picked
since is kept. The plugin's settings stay behind in Plasma's config, which does nothing without it.

## Tests

```sh
python3 -m unittest discover tests
```

## Backend

```sh
systemctl --user restart cyberhud     # restart
systemctl --user status cyberhud      # is it running?
journalctl --user -u cyberhud -f      # logs
curl -s http://127.0.0.1:47800/api/stats | python3 -m json.tool
```

Use another port: `CYBERHUD_PORT=47900 ./install.sh`.

## Colors

All colors are CSS variables at the top of `web/index.html`, in the `:root` block:

| Variable | Default | Used for |
|---|---|---|
| `--bg` | `#05010a` | background, rain fade |
| `--yellow` | `#FCEE0A` | hostname, CPU/DATA panels, hazard stripe, readings past their first limit |
| `--cyan` | `#00F0FF` | clock, NET panel, traces |
| `--magenta` | `#FF2A6D` | MEM/GPU panels, readings past their second limit |
| `--dim` | `#5f93a8` | labels in the header and footer |
| `--label`, `--note`, `--line` | `#8fb4c4`, `#6f93a5`, `#5d8092` | on the panels: names, statistics and scales, grids and units |
| `--bright` | `#E8F9FF` | values |
| `--panel` | `rgba(5,3,14,.9)` | panel fill |
| `--scanlines` | `.22` | CRT lines (the rain's brightness follows the load: `CONFIG.rainOpacity`) |

The canvas traces and rain read these variables too, so one edit recolors everything.
A panel's accent comes from its class: `class="panel inst yellow|cyan|magenta"`.

## Layout

The page is authored at 1080 px tall and scaled to the screen, so sizes in the CSS are
in "1080p pixels".

- **Rows**: `#stage { grid-template-rows: ... }`. The CPU/GPU row is 350 px, the bottom row
  206 px, and MEM/DATA/NET take what is left.
- **Top row**: `#hero` holds CPU and GPU side by side, or only CPU without an NVIDIA GPU.
- **Middle row**: `#mid`. Reorder the `<section>`s inside it to move panels.
- **Bottom row**: `#procs` holds the weather and the news.
- **Inside CPU, GPU, MEM, DATA and NET**: the `INST` table in the script. It lists each panel's
  traces (name, unit, range, limits) and where things go in it.
- **Panel corner cut**: `--cut`.
- **Bottom gap for the Plasma panel**: `CONFIG.reserveBottom` (58 px by default).

Behaviour knobs (fps, rain density, trace length, glitch timing) are in the `CONFIG`
object at the top of the `<script>`.

## What the colors and the rain say

- **Traces** show the last 90 seconds and zoom in on what happened in them, so read the scale beside
  each. The thin gauge next to it shows where that is in the full range. The small triangle marks the peak.
- **Thread activity** has a row per CPU thread, the two of a core together, on a log color scale.
- **Readings** are white and their traces cyan, then yellow, then magenta as they pass their limits
  (`CONFIG.warn`), which are marked on the gauges and drawn as dashed lines when in view.
- **Panels** light up when busy (`CONFIG.wake`).
- **The rain** falls faster, denser and brighter with the load, and turns from cyan to yellow and
  magenta as the hotter of CPU and GPU warms up (`CONFIG.rainSpeed`, `rainDensity`, `rainHeat`).

## Weather and tech news

Set your town in `~/.config/cyberhud/config.json`; it is picked up within seconds, no restart needed:

```json
{
  "town": "Springfield, Illinois",
  "units": "us"
}
```

Use `"Town"`, `"Town, State"` or `"Town, Country"`, and `"units": "metric"` for °C and km/h. The news
sources can be replaced with any RSS or Atom feeds (`https://` only), by adding for example
`"news": {"MY SITE": "https://example.com/feed"}`.

These two panels are the only part of CyberHUD that uses the internet. The forecast comes from
Open-Meteo every 15 minutes: it gets the town's name once, to find it, then its position rounded to
about 10 km. With no town set, nothing is asked. The headlines come from the sites' public feeds every
20 minutes, minus shopping posts and reviews. Nothing is fetched while the screen is locked, and with no
internet the panels keep the last data and show how old it is.

Previews: `?mock=1&sky=73` (any WMO weather code, or `none`), and `?mock=busy` for a PC under load.

## Red alert

When something goes wrong the whole HUD turns red, a blinking banner over the hazard
stripe names the problem, the panel at fault flashes its border and the hostname glitches
every 1–2 s. It triggers on:

| Condition | Default |
|---|---|
| CPU temperature | ≥ 85 °C |
| GPU temperature | ≥ 83 °C |
| RAM in use | ≥ 92% |
| any disk | ≥ 95% full |
| a disk or NAS share | stops responding (`LINK DOWN`) |

A problem must last 3 s to raise the alert, and everything must be fine for 10 s to clear
it, so a brief spike doesn't flicker. All of this is in `CONFIG.alert` at the top of the
`<script>`. The red palette is the `:root.alert` block under the normal colors.

## Now playing

The middle of the header shows the track from any MPRIS media player (Spotify, VLC,
Firefox, Chrome, ...): title, artist // album, play state and a progress bar. A playing
player wins over a paused one, and the one already shown is kept while it stays active.
The section is hidden when nothing is playing or paused. It needs PyGObject
(`python3-gi`, preinstalled on KDE desktops); without it the section just stays hidden.

## Random events

Every 2–4 hours (random) a short cosmetic show plays for about 25 seconds, then everything
goes back to normal:

| Event | Preview | What happens |
|---|---|---|
| ICE failure (Cyberpunk) | `?event=ice` | ICE integrity drains, a netrunner trace runs, countermeasures restore it |
| Pattern Blue (Evangelion) | `?event=angel` | NERV hex EMERGENCY band, then the three MAGI vote on the response |
| The Laughing Man (Ghost in the Shell: SAC) | `?event=laughing` | the hostname gets hacked, the logo spins, Section 9 loses the trace |

### Minor glitches

Between those, every 3–6 minutes (random), something small goes wrong for a few seconds:

| Glitch | Preview | What happens |
|---|---|---|
| Signal tear | `?event=tear` | one or two panels shudder sideways with their colors split |
| Signal lost | `?event=signal` | a panel's feed drops to static (NO SIGNAL / FEED LOST / LINK DROPPED), then comes back |
| Data corruption | `?event=corrupt` | a panel's readouts rot into garbage (CRC ERR), then a repair pass restores them |
| Power fluctuation | `?event=brownout` | the whole HUD browns out and flickers, the rain stalls, the PSU reports a 12V dip |
| Inbound probe | `?event=probe` | someone scans your ports; the NET panel and ICE show it, the ICE deflects it |
| Alignment fault | `?event=drift` | a panel gets knocked out of its slot, then recalibrates back |
| Sensor fault | `?event=sky` | the weather flips through every sky, then settles on an impossible one (acid rain, ash fall, blood moon ...), which can tint the rain too |
| Signal hijack | `?event=hijack` | the tech news switches to Arabic script word by word, right to left, then gets decoded back |
| Net dive | `?event=dive` | the GPU's traces lift off and become a landscape, flown over to the Blackwall, which splits open and slams shut |
| Routing fault | `?event=reroute` | two panels trade places for a few seconds |

A panel whose readings are taken over by a glitch pauses its stats updates and catches up as soon as it
ends. The net dive and the routing fault leave the numbers live. None of the last five glitches
comes round again.
The gap between glitches is `CONFIG.events.minorEveryMin`.

### Corporate takeover

Once a day, at a random time between 09:00 and 23:00 (one that comes due outside those hours,
postponed or with the machine off, moves to the next time within them), a corp makes a hostile takeover of the
machine. Your panels are seized one after the other, and the corp's control room comes up in their
place, running on this machine's real readings. Every couple of minutes it has a set piece of its
own. KDE goes with it: the backend switches the color scheme (windows, apps) and the Plasma theme
(taskbar, popups) to the corp's colors. After 25 minutes the room shuts down panel by panel, the
HUD comes back and KDE gets your own scheme and theme back. There are at least 8 hours between
takeovers, and it is never the
same corp two days running. A real red alert brings the monitors back at once, and the minor
glitches and major events wait until the corp has gone.

Your color scheme and Plasma theme are saved in `~/.local/state/cyberhud/reskin.json` before
the first switch. If the machine goes down mid-takeover they are restored the next time the
backend starts (once the takeover is over), and `uninstall.sh` restores them too. The record is
only dropped once KDE reads back as restored. Until then the backend retries, waiting longer
each time, and after about an hour it gives up until its next start; `uninstall.sh` keeps the
record and says so. A copy of your own scheme and theme stays in `reskin-user.json`, so a
takeover never mistakes a CyberHUD scheme for yours, and if the record is lost or damaged KDE
goes back to that copy. When the backend stops (logout, a reinstall) your colors are put back
too, so the login and lock screens aren't left in a corp's; if its time isn't up, the takeover
picks up again at the next start. If you replace both the corp's scheme and its theme during
the takeover, your choice is kept when it ends; replace only one and it is overwritten. Apps
that ignore KDE colors (Chrome, Discord and other Electron or GTK apps) keep their own. To keep
takeovers on the wallpaper only, install with `CYBERHUD_RESKIN=0 ./install.sh`; later installs
keep that choice until you pass `CYBERHUD_RESKIN=1`.

| Corp | Control room | Set piece | Preview |
|---|---|---|---|
| Arasaka (Cyberpunk) | counterintelligence: every CPU thread under watch, files on the busiest processes | full sweep | `?corp=arasaka` |
| Militech (Cyberpunk) | fire control: the threads as contour terrain, processes as tracks over it (their places are made up, their height is CPU share) | fire mission | `?corp=militech` |
| Shinra (Final Fantasy VII) | mako reactor: the threads well up in the core, the GPU drives the beam | mako surge | `?corp=shinra` |
| Weyland-Yutani (Alien) | ship's bridge: a descent steered by CPU and GPU load, and MU-TH-UR answering with real readings | turbulence | `?corp=weyland` |
| Tessier-Ashpool (Neuromancer) | the matrix: threads, processes, disks and GPU as a city of light | a wall of ICE | `?corp=tessier` |

`?corp=NAME` on its own shows that corp's control room. `?event=takeover` plays the takeover
(add `&corp=NAME` to choose the corp) and `?event=reclaim` plays the end of one. Timing is in
`CONFIG.corp`. Some logos are fan renditions, but the Arasaka and Shinra ones are traced from
the official logos, and the names belong to their owners. Rethink this before making the repo
public, and note that removing them later leaves them in the git history.

### Getaway

A rare surprise: every 3–7 days (random), at a time between 10:00 and 23:00, the HUD's glass
breaks. Two impacts crack it, the panels fall out of the frame, and behind them you're at the
wheel of a 70s-style sports car doing 200 down a wet skyway with the NCPD on your tail. It
lasts 30 minutes:

- the city starts as a smudge on the horizon and grows the whole time, until the towers fill
  the windshield
- red and blue light washes through the cabin, and the mirror shows the units behind you
- the dash radio carries NCPD dispatch chatter (a nod to the NCPD Dispatch mod: bounties for
  contractors on call, a Fixer-on-Call request), and the windshield readout shows speed and heat
- every minute or two something happens: shots crack the windshield (and sometimes kill a
  gauge), an AV sweeps its searchlight over the car, you thread a truck at the last moment, an
  EMP drone blacks out the dash, a PIT attempt shoves you across lanes, or you lose them for a
  while in an underpass

At the end you dive down-level into a tunnel, dispatch loses you, and the glass comes back
together into the HUD. The damage lasts only for that chase. The gauges are scenery (only the
clock is real), and KDE's colors are never touched. A real red alert brings the monitors back
at once; the chase carries on behind them and returns when the alert clears. Nothing else
plays during a chase: glitches, events and a takeover wait until it's over. It is drawn in
place of the digital rain, at the rain's frame rate, so it costs about the same.

| Preview | What it shows |
|---|---|
| `?event=getaway` | the break-out, then the chase (`&getaway=N` makes it N minutes) |
| `?getaway=N` | straight into an N-minute chase |
| `?event=escape` | the last 20 seconds of a chase and its ending |

To start a real one now (every screen follows it):

```sh
curl -X POST "http://127.0.0.1:47800/api/schedule?kind=getaway&at=$(date +%s)"
```

Outside 10:00–23:00 that moves it to the next time within those hours. Timing is in
`CONFIG.getaway`. A chase in progress is kept in `schedule.json`, so a reload picks it up where
it was (without the damage).

Using **Show Desktop** (Meta+D) plays a glitch right away, unless an event ran in the last
90 seconds, so you get to see them even though the desktop is usually covered by windows.

The backend keeps the schedule (and any takeover in progress) in `~/.local/state/cyberhud/schedule.json`, so reinstalling,
logging in again or restarting Plasma carries on with the same countdown (anything that came
due while the machine was off plays a few minutes after login). Every screen follows the
same schedule. To see what ran, and what was postponed and why:

```sh
journalctl --user -u cyberhud | grep event
```

Events never start while the screen is locked, a fullscreen window is focused or a real red
alert is up, and any of those ends a running event at once. They look nothing like the red
alert, so a real problem is never mistaken for a show. Timing is in `CONFIG.events`.

## Watchdog

The page can stop without its renderer dying, so `main.qml` asks it every 30 s how long ago it
last polled the backend. Two bad answers in a row, stale or none at all, reload the page. If
that doesn't bring it back, `contents/code/restart-shell.sh` restarts plasmashell, at most once
per 30 minutes. That step waits while the screen is locked, as nobody can see the page then,
and while the backend doesn't answer, as a restart can't fix that.

Each step logs an `event: watchdog reload|deferred|restart hung|stale` line, followed by a
`watchdog diag` line: when the wallpaper (not a browser tab) last polled, the lock and monitor state, and how plasmashell's
and the renderer's threads stand. To see them:

```sh
journalctl --user -u cyberhud | grep watchdog
```

If the desktop ever goes missing (no panel or wallpaper), `systemctl --user restart
plasma-plasmashell` brings it back without logging out.

## Preview without installing

Open `web/index.html?mock=1` in a browser to see it with fake data (add `&alert=1` for red alert), or
`http://127.0.0.1:47800/` for live data.

## Performance

Measured on this machine (i7-6700K, RTX 2070 Super, 1920×1080), adding up the WebEngine
renderer, plasmashell, kwin and Xorg:

| Setting | CPU (one core = 100%) |
|---|---|
| default (rain at 20 fps) | ~21% |
| `?fps=12` | ~17% |
| `?rain=0` (no rain) | ~11% |
| screen locked | near 0 (nothing is drawn) |

(Measured 2026-10-09, 30 s each, desktop otherwise idle.) The backend itself uses about 1%
of one core. Every frame the page draws becomes a full-screen texture that plasmashell has
to repaint, so the page keeps frames rare. The traces slide and the weather and news are drawn inside the
rain's frames, taking turns, so they add none of their own. Each panel picks up new readings at
its own moment within the second, so the screen ripples instead of changing all at once. With
the rain off the traces step once a second instead, and updates are batched into four slots per
second, plus the clock's half-second tick.

To change these, add URL options to the wallpaper URL (right-click desktop >
Configure Desktop and Wallpaper > CyberHUD > Dashboard URL), for example
`http://127.0.0.1:47800/?fps=12&rain=0`:

| Option | Effect |
|---|---|
| `fps=N` | rain frame rate (default 20) |
| `rain=0` | no digital rain |
| `crt=0` | no scanline/vignette overlay |
| `bottom=N` | space kept clear for the Plasma panel, in 1080p pixels (default 58) |
| `alert=1` | force red alert on, to preview it |
| `event=NAME` | play an event 2 s after load: `ice`, `angel`, `laughing`, a minor glitch: `tear`, `signal`, `corrupt`, `brownout`, `probe`, `drift`, `sky`, `hijack`, `dive`, `reroute`, the corporate `takeover` / `reclaim`, or the `getaway` / `escape` |
| `corp=NAME` | show a corp's control room: `arasaka`, `militech`, `shinra`, `weyland`, `tessier` |
| `getaway=N` | jump straight into an N-minute getaway chase (with `event=getaway`: its length) |

## Notes

- Animations run at 20 fps and stop while the screen is locked (the backend listens for
  `org.freedesktop.ScreenSaver.ActiveChanged`), while the focused window is fullscreen (a game
  or video hides the wallpaper anyway; checked with `xprop` every 2 s), or the page is hidden.
- Plasma creates one wallpaper per screen, so every monitor gets its own copy of the
  dashboard, all sharing the same backend.
- Disk usage is refreshed every 10 s on its own thread, so a NAS that stops responding
  shows `LINK DOWN` instead of freezing the stats.
