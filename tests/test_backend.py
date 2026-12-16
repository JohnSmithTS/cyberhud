#!/usr/bin/env python3
"""Tests that never touch the real KDE session: KDE is faked, and uninstall.sh runs with every
outside command stubbed and a temporary home. Run with: python3 -m unittest discover tests"""

import contextlib
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="cyberhud-test-")
os.environ["XDG_STATE_HOME"] = TMP      # read when the backend is imported
os.environ["XDG_CONFIG_HOME"] = TMP
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "backend"))

import cyberhud_server as hud  # noqa: E402

OWN = ("Cyberpunk2077", "cyberpunk2077")
CORP = ("CyberHUDShinra", "cyberhud-shinra")


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class FakeKDE(hud.Reskin):
    """The real state machine, with KDE and the background thread replaced."""

    def __init__(self, schedule):
        self.look = OWN
        self.can_apply = True
        self.applied = []
        self.gtk_resumes = 0
        super().__init__(schedule)

    def run(self):
        pass

    def _current(self):
        return self.look

    def _apply(self, scheme, theme):
        self.applied.append((scheme, theme))
        if self.can_apply:
            self.look = (scheme, theme)

    def _write_files(self, corp, name):
        pass

    def _pause_gtk(self):
        pass

    def _resume_gtk(self):
        self.gtk_resumes += 1


class ReskinTest(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(hud.STATE_DIR, ignore_errors=True)
        self.schedule = hud.Schedule(os.path.join(hud.STATE_DIR, "schedule.json"))
        self.kde = FakeKDE(self.schedule)

    def start_takeover(self):
        self.assertTrue(self.schedule.set_takeover("shinra", time.time() + 3600))
        self.kde.check()
        self.assertEqual(self.kde.look, CORP)

    def end_takeover(self):
        self.schedule.takeover["until"] = time.time() - 1

    def test_a_chase_leaves_kde_alone(self):
        self.assertTrue(self.schedule.set_chase(time.time(), time.time() + 1800))
        self.kde.check()
        self.assertEqual(self.kde.applied, [])
        self.assertEqual(self.kde.look, OWN)

    def test_takeover_saves_and_restores_the_users_own(self):
        self.start_takeover()
        self.assertEqual(self.kde._load()["scheme"], OWN[0])
        self.end_takeover()
        self.kde.check()
        self.assertEqual(self.kde.look, OWN)
        self.assertFalse(os.path.exists(self.kde.state_path))

    def test_failed_restore_backs_off_then_gives_up(self):
        self.start_takeover()
        self.end_takeover()
        self.kde.applied.clear()
        self.kde.can_apply = False
        self.kde.check()
        self.kde.check()    # still within the wait
        self.assertEqual(len(self.kde.applied), 1)
        for _ in range(hud.RESTORE_TRIES * 2):
            self.kde.restore_at = 0
            self.kde.check()
        self.assertEqual(len(self.kde.applied), hud.RESTORE_TRIES)
        self.assertGreater(self.kde.gtk_resumes, 0)
        self.assertTrue(os.path.exists(self.kde.state_path), "the record stays for the next start")

    def test_wait_between_failed_restores_grows_to_a_limit(self):
        self.start_takeover()
        self.end_takeover()
        self.kde.can_apply = False
        waits = []
        for _ in range(hud.RESTORE_TRIES - 1):
            self.kde.restore_at = 0
            self.kde.check()
            waits.append(self.kde.restore_at - time.time())
        self.assertEqual(waits, sorted(waits, key=lambda w: round(w)))
        self.assertLessEqual(waits[-1], hud.RESTORE_MAX_WAIT)

    def test_a_look_the_user_picked_is_kept(self):
        self.start_takeover()
        self.end_takeover()
        self.kde.applied.clear()
        self.kde.look = ("BreezeDark", "breeze-dark")
        self.kde.check()
        self.assertEqual(self.kde.applied, [])
        self.assertEqual(self.kde.look, ("BreezeDark", "breeze-dark"))
        self.assertFalse(os.path.exists(self.kde.state_path))

    def test_lost_record_goes_back_to_the_last_seen(self):
        self.start_takeover()
        os.remove(self.kde.state_path)
        self.end_takeover()
        self.kde.check()
        self.assertEqual(self.kde.look, OWN)
        self.assertFalse(os.path.exists(self.kde.state_path))

    def test_damaged_record_goes_back_to_the_last_seen(self):
        self.start_takeover()
        with open(self.kde.state_path, "w") as f:
            f.write("{not json")
        self.end_takeover()
        self.kde.check()
        self.assertEqual(self.kde.look, OWN)

    def test_lost_record_retries_until_it_works(self):
        self.start_takeover()
        os.remove(self.kde.state_path)
        self.end_takeover()
        self.kde.can_apply = False
        self.kde.check()
        self.assertEqual(self.kde.look, CORP)
        self.kde.can_apply = True
        self.kde.restore_at = 0
        self.kde.check()
        self.assertEqual(self.kde.look, OWN)

    def test_lost_record_with_no_last_seen_is_left_alone(self):
        self.kde.look = CORP
        self.kde.check()
        self.assertEqual(self.kde.applied, [])
        self.assertFalse(os.path.exists(self.kde.state_path))

    def test_kde_is_only_read_for_a_lost_record_once_a_minute(self):
        reads = []
        self.kde._current = lambda: reads.append(1) or OWN
        for _ in range(3):
            self.kde.check()
        self.assertEqual(len(reads), 1)


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "schedule-test.json")
        if os.path.exists(self.path):
            os.remove(self.path)
        self.schedule = hud.Schedule(self.path)

    def test_rejects_bad_times_and_kinds(self):
        now = time.time()
        self.assertTrue(self.schedule.set("minor", now + 60))
        for kind, at in (("minor", now + 31 * 86400), ("minor", now - 2 * 86400), ("nope", now),
                         ("minor", float("nan")), ("minor", float("inf"))):
            self.assertFalse(self.schedule.set(kind, at), (kind, at))

    def test_rejects_bad_takeovers(self):
        now = time.time()
        self.assertTrue(self.schedule.set_takeover("shinra", now + 60))
        for corp, until in (("Shinra", now), ("../etc", now), ("x" * 17, now), ("shinra", now + 2 * 86400)):
            self.assertFalse(self.schedule.set_takeover(corp, until), (corp, until))

    def test_rejects_bad_chases(self):
        now = time.time()
        self.assertTrue(self.schedule.set_chase(now, now + 1800))
        for start, until in ((now, now - 1), (now, now + 3 * 3600), (now - 2 * 86400, now),
                             (now, float("nan")), (float("inf"), now)):
            self.assertFalse(self.schedule.set_chase(start, until), (start, until))
        self.assertEqual(self.schedule.chase, {"start": now, "until": now + 1800})

    def test_one_corp_a_day(self):
        now = time.time()
        self.assertTrue(self.schedule.set("corp", now + 60))
        self.schedule.set_takeover("shinra", now + 3600)
        tomorrow = now + 3600 + hud.CORP_REST + 60
        self.assertTrue(self.schedule.set("corp", tomorrow))
        for at in (now + 600, now + 2 * 3600):    # a background tab postponing the one that just ran
            self.assertFalse(self.schedule.set("corp", at))
        self.assertEqual(self.schedule.due["corp"], tomorrow)
        self.assertTrue(self.schedule.set("minor", now + 600))

    def test_a_chase_survives_a_reload(self):
        now = time.time()
        self.schedule.set("getaway", now + 86400)
        self.schedule.set_chase(now, now + 1800)
        again = hud.Schedule(self.path)
        self.assertEqual(again.chase, {"start": now, "until": now + 1800})
        self.assertEqual(again.get()["getaway"], now + 86400)

    def test_survives_a_reload_and_a_damaged_file(self):
        at = time.time() + 60
        self.schedule.set("major", at)
        self.assertEqual(hud.Schedule(self.path).due["major"], at)
        with open(self.path, "w") as f:
            f.write("[1, 2")
        self.assertIsNone(hud.Schedule(self.path).due["major"])


class TraceSampleTest(unittest.TestCase):
    """What /api/history keeps has the shape of /api/stats, as the page reads both with the same code."""
    STATS = {
        "ts": 12.5, "host": "x", "procs": {"cpu": [], "mem": []},
        "cpu": {"model": "m", "cores": 2, "threads": 4, "total": 5.0, "per": [1, 2, 3, 14], "freq": 3.1, "temp": None,
                "load": [.5, .4, .3]},
        "mem": {"total": 100, "used": 40, "pct": 40.0, "swap_total": 0},
        "io": {"read": 10.7, "write": 0.0, "nvme_temp": None},
        "net": {"iface": "e", "ip": None, "down": 3.9, "up": 1.2},
        "gpu": {"name": "g", "util": 7, "temp": 40, "power": 20.1, "power_limit": 215.0, "mem_used": 1, "mem_total": 8},
    }

    def test_keeps_what_the_traces_need(self):
        s = hud.trace_sample(self.STATS)
        self.assertEqual(s["ts"], 12.5)
        self.assertEqual(s["cpu"], {"total": 5.0, "per": [1, 2, 3, 14], "freq": 3.1, "temp": None, "load": [.5], "threads": 4})
        self.assertEqual((s["mem"], s["io"], s["net"]), ({"used": 40, "total": 100}, {"read": 10, "write": 0}, {"down": 3, "up": 1}))
        self.assertEqual(s["gpu"]["util"], 7)
        self.assertIsNone(s["gpu"]["fan"])      # not every card has one
        self.assertNotIn("procs", s)

    def test_without_a_gpu(self):
        self.assertIsNone(hud.trace_sample({**self.STATS, "gpu": None})["gpu"])


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.collector = types.SimpleNamespace(
            lock=threading.Lock(), snapshot=b'{"cpu":{}}', history=[], last_poll=None,
            locker=types.SimpleNamespace(locked=True), feeds=types.SimpleNamespace(body=b'{"news":[]}'),
            schedule=hud.Schedule(os.path.join(TMP, "schedule-http.json")),
            reports=[])
        cls.collector.watchdog_report = lambda: cls.collector.reports.append(1)
        hud.Handler.collector = cls.collector
        cls.server = hud.Server(("127.0.0.1", 0), hud.Handler)
        cls.port = cls.server.server_address[1]
        hud.PORT = cls.port     # the Origin the backend accepts
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def ask(self, method, path, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, headers=headers)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_state_only_changes_by_post(self):
        for path in ("/api/schedule?kind=corp&at=%d" % time.time(), "/api/event?kind=major&name=x&state=start",
                     "/api/takeover?corp=shinra&until=%d" % time.time(),
                     "/api/chase?start=%d&until=%d" % (time.time(), time.time() + 60)):
            self.assertEqual(self.ask("GET", path)[0], 405, path)
        self.assertIsNone(self.collector.schedule.due["corp"])

    def test_other_sites_cannot_post(self):
        path = "/api/schedule?kind=corp&at=%d" % time.time()
        self.assertEqual(self.ask("POST", path, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.ask("POST", path, Origin="null")[0], 403)
        self.assertIsNone(self.collector.schedule.due["corp"])

    def test_the_page_and_the_wallpaper_can_post(self):
        at = time.time() + 60
        path = "/api/schedule?kind=minor&at=%f" % at
        self.assertEqual(self.ask("POST", path, Origin=f"http://127.0.0.1:{self.port}"), (200, b'{"ok":true}'))
        self.assertEqual(self.ask("POST", path), (200, b'{"ok":true}'))     # QML sends no Origin
        self.assertAlmostEqual(self.collector.schedule.due["minor"], at, places=3)

    def test_host_is_checked(self):
        self.assertEqual(self.ask("GET", "/api/stats", Host="evil.example")[0], 403)
        self.assertEqual(self.ask("POST", "/api/event?kind=x", Host="evil.example")[0], 403)

    def test_only_the_web_folder_is_served(self):
        self.assertEqual(self.ask("GET", "/")[0], 200)
        self.assertEqual(self.ask("GET", "/fonts/")[0], 404)
        self.assertEqual(self.ask("GET", "/../backend/cyberhud_server.py")[0], 404)

    def test_feeds_are_served(self):
        self.assertEqual(self.ask("GET", "/api/feeds"), (200, b'{"news":[]}'))

    def test_lock_state_does_not_count_as_a_poll(self):
        self.collector.last_poll = None
        self.assertEqual(self.ask("GET", "/api/lock"), (200, b'{"locked":true}'))
        self.assertIsNone(self.collector.last_poll)
        self.ask("GET", "/api/stats")      # a browser tab
        self.assertIsNone(self.collector.last_poll)
        self.ask("GET", "/api/stats?from=wallpaper")
        self.assertIsNotNone(self.collector.last_poll)

    def test_a_watchdog_event_logs_a_report(self):
        self.collector.reports.clear()
        self.ask("POST", "/api/event?kind=major&name=x&state=start")
        self.assertEqual(self.collector.reports, [])
        self.ask("POST", "/api/event?kind=watchdog&name=reload&why=hung")
        self.assertEqual(self.collector.reports, [1])


    def test_only_dropped_connections_are_quiet(self):
        for error, quiet in ((BrokenPipeError(), True), (ConnectionResetError(), True), (ValueError("x"), False)):
            out = io.StringIO()
            with contextlib.redirect_stderr(out):
                try:
                    raise error
                except Exception:
                    self.server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(out.getvalue() == "", quiet, error)


def rss(*items):
    return ("<rss><channel><title>Site</title>" + "".join(
        f"<item><title>{t}</title><pubDate>{w}</pubDate></item>" for t, w in items) + "</channel></rss>").encode()


class FeedsTest(unittest.TestCase):
    NOW = 1765800000.0     # 2025-12-15 12:00 UTC
    DATE = "Mon, 15 Dec 2025 11:00:00 +0000"
    TOWNS = [{"name": "Springfield", "latitude": 39.80172, "longitude": -89.64371, "admin1": "Illinois",
              "country": "United States", "country_code": "US"},
             {"name": "Springfield", "latitude": 42.10148, "longitude": -72.58981, "admin1": "Massachusetts",
              "country": "United States", "country_code": "US"}]

    def setUp(self):
        self.asked, self.online = [], True
        self.locker = types.SimpleNamespace(locked=False)
        for path in (hud.CONFIG_FILE, os.path.join(hud.STATE_DIR, "feeds.json")):
            with contextlib.suppress(OSError):
                os.remove(path)
        self.feeds = self.make()

    def make(self):
        return hud.Feeds(self.locker, get=self.get, start=False)

    def get(self, url):
        self.asked.append(url)
        if not self.online:
            raise OSError("offline")
        if "geocoding" in url:
            return json.dumps({"results": self.TOWNS} if "springfield" in url else {}).encode()
        if "api.open-meteo" in url:
            return json.dumps({
                "current": {"temperature_2m": 41.2, "apparent_temperature": 37, "relative_humidity_2m": 50,
                            "wind_speed_10m": 6, "weather_code": 71},
                "hourly": {"time": [1, 2], "temperature_2m": [40, 41], "precipitation_probability": [10, None]},
                "daily": {"temperature_2m_max": [47, 48], "temperature_2m_min": [33, 30], "sunrise": [1, 3], "sunset": [2, 4]},
            }).encode()
        return rss(("News from " + url.split("/")[2], self.DATE))

    def configure(self, text):
        os.makedirs(os.path.dirname(hud.CONFIG_FILE), exist_ok=True)
        with open(hud.CONFIG_FILE, "w") as f:
            f.write(text)

    def answer(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.feeds.step(self.NOW)
        return json.loads(self.feeds.body)

    def test_titles_are_cleaned_and_shopping_is_dropped(self):
        raw = rss(("A &amp;amp; B &lt;i&gt;now&lt;/i&gt;\n 2 &lt; 3", self.DATE), ("Best Deals on TVs", self.DATE),
                  ("No date", "soon"))
        self.assertEqual(hud.parse_feed(raw), [("A & B now 2 < 3", int(self.NOW) - 3600)])

    def test_atom_is_read_and_entities_are_refused(self):
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title>'
                b'<updated>2025-12-15T11:00:00Z</updated></entry></feed>')
        self.assertEqual(hud.parse_feed(atom), [("T", int(self.NOW) - 3600)])
        with self.assertRaises(ValueError):
            hud.parse_feed(b'<!DOCTYPE x [<!ENTITY a "aa">]>' + atom)

    def test_news_is_mixed(self):
        now = int(self.NOW)
        news = hud.mix_news({"A": [(f"a{i}", now - i) for i in range(6)], "B": [("b", now - 90), ("old", now - 9 * 86400)],
                             "C": [("A1", now - 95), ("c", now + 500)]}, now)
        self.assertEqual([r[1] for r in news], ["a0", "c", "a1", "b", "a2", "a3"])
        self.assertEqual(news[1][2], now)      # never from the future

    def test_no_town_means_no_weather_request(self):
        a = self.answer()
        self.assertEqual((a["weather"], a["note"]), (None, "NO TOWN SET"))
        self.assertEqual(len(a["news"]), len(hud.NEWS_SOURCES))
        self.assertFalse([u for u in self.asked if "open-meteo" in u])

    def test_the_right_town_is_found_and_rounded(self):
        for town, lat in (("Springfield, MA", "42.1"), ("springfield,illinois", "39.8"), ("Springfield", "39.8")):
            self.asked.clear()
            self.configure(json.dumps({"town": town}))
            a = self.answer()
            url = self.asked[-1]
            self.assertIn(f"latitude={lat}&", url)
            self.assertIn("temperature_unit=fahrenheit", url)
            self.assertEqual((a["note"], a["weather"]["code"], a["weather"]["place"]), (None, 71, "Springfield"))
        self.configure('{"town": "Springfield, Texas"}')
        self.assertEqual(self.answer()["note"], "TOWN NOT FOUND")
        self.configure('{"town": oops')
        self.assertEqual(self.answer()["note"], "CONFIG UNREADABLE")

    def test_the_last_answer_survives_being_offline_and_a_restart(self):
        self.configure('{"town": "Springfield, IL", "units": "metric"}')
        before = self.answer()
        self.assertNotIn("fahrenheit", self.asked[-1])
        self.asked.clear()
        self.feeds = self.make()
        self.assertEqual(self.answer(), before)
        self.assertEqual(self.asked, [])        # still fresh: a restart asks for nothing
        self.online, self.NOW = False, self.NOW + 3600
        self.assertEqual(self.answer(), before)
        tried = len(self.asked)
        self.assertEqual(self.answer(), before)
        self.assertEqual(len(self.asked), tried)    # and waits before it tries again

    def test_one_dead_source_keeps_its_last_headlines(self):
        self.answer()
        get, self.NOW = self.get, self.NOW + hud.NEWS_EVERY
        self.feeds.get = lambda u: get(u) if "verge" not in u else (_ for _ in ()).throw(OSError())
        self.assertIn("THE VERGE", [n[0] for n in self.answer()["news"]])
        # it alone is asked again soon, and only once
        for wait, expected in ((hud.NEWS_RETRY, ["www.theverge.com"]), (hud.NEWS_RETRY, [])):
            asked, self.NOW = [], self.NOW + wait
            self.feeds.get = lambda u: asked.append(u.split("/")[2]) or (_ for _ in ()).throw(OSError())
            self.assertEqual(len(self.answer()["news"]), len(hud.NEWS_SOURCES))
            self.assertEqual(asked, expected)

    def test_nothing_is_fetched_while_locked(self):
        self.locker.locked = True
        self.answer()
        self.assertEqual(self.asked, [])

    def test_only_https_is_fetched(self):
        for url in ("file:///etc/passwd", "http://example.com/"):
            with self.assertRaises(ValueError):
                hud.http_get(url)


class MountsTest(unittest.TestCase):
    def test_reads_names_with_spaces(self):
        path = os.path.join(TMP, "mounts")
        with open(path, "w") as f:
            f.write("/dev/sda2 / ext4 rw 0 0\n/dev/sdc1 /media/u/Small\\040Games ntfs3 rw 0 0\n//nas/a\\040b /mnt/nas cifs rw 0 0\n\n")
        self.assertEqual(hud.mounted(path), [("/dev/sda2", "/", "ext4"), ("/dev/sdc1", "/media/u/Small Games", "ntfs3"),
                                             ("//nas/a b", "/mnt/nas", "cifs")])

    def test_matches_psutil(self):
        theirs = {(p.device, p.mountpoint, p.fstype) for p in hud.psutil.disk_partitions(all=True)}
        ours = {("" if dev == "none" else dev, mount, fs) for dev, mount, fs in hud.mounted()}   # psutil blanks "none"
        self.assertEqual(ours, theirs)


class DiagnosticsTest(unittest.TestCase):
    def test_threads_summary(self):
        self.assertRegex(hud.threads_summary(os.getpid()), r"^main=\w/\S* threads=\d+ R=\d+ D=\d+$")


    def test_wallpaper_processes_are_recognized(self):
        engine = b"/usr/lib/x86_64-linux-gnu/qt5/libexec/QtWebEngineProcess"
        for cmdline, label in ((b"/usr/bin/plasmashell\0--no-respawn\0", "plasmashell"),
                               (engine + b" --type=renderer --disable-speech-api\0\0\0", "renderer"),  # rewritten
                               (engine + b"\0--type=renderer\0", "renderer"),
                               (engine + b" --type=zygote --application-name=plasmashell\0", None),
                               (b"/bin/bash\0-c\0pgrep plasmashell QtWebEngineProcess --type=renderer\0", None),
                               (b"/opt/google/chrome/chrome\0--type=renderer\0", None), (b"", None)):
            self.assertEqual(hud.wallpaper_label(cmdline), label, cmdline)


class PageTest(unittest.TestCase):
    def test_backend_palettes_match_the_page(self):
        with open(os.path.join(REPO, "web", "index.html")) as f:
            page = f.read()
        for corp, (bg, acc, sec, hot, fg, dim) in hud.Reskin.PALETTES.items():
            rule = re.search(r":root\[data-corp=%s\] \{(.*?)\}" % corp, page, re.S)
            self.assertTrue(rule, corp)
            css = dict(re.findall(r"--([a-z-]+):\s*(#[0-9A-Fa-f]{6})", rule.group(1)))
            self.assertEqual({k: css.get(k, "").lower() for k in ("bg", "yellow", "cyan", "magenta", "bright", "dim")},
                             {"bg": bg.lower(), "yellow": acc.lower(), "cyan": sec.lower(),
                              "magenta": hot.lower(), "bright": fg.lower(), "dim": dim.lower()}, corp)


class ShellTest(unittest.TestCase):
    def test_syntax(self):
        for shell, path in (("bash", "install.sh"), ("bash", "uninstall.sh"),
                            ("sh", "plasma/com.rxdread.cyberhud/contents/code/restart-shell.sh")):
            subprocess.run([shell, "-n", os.path.join(REPO, path)], check=True)


class UninstallTest(unittest.TestCase):
    """uninstall.sh with every command that reaches outside stubbed, and a temporary home."""

    def stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.bin = os.path.join(self.home, "bin")
        self.state = os.path.join(self.home, "state", "cyberhud")
        self.data = os.path.join(self.home, "data")
        self.log = os.path.join(self.home, "calls.log")
        os.makedirs(self.bin)
        os.makedirs(self.state)
        os.makedirs(os.path.join(self.data, "color-schemes"))
        self.scheme_file = os.path.join(self.data, "color-schemes", "CyberHUDShinra.colors")
        open(self.scheme_file, "w").close()
        self.write_look(*CORP)
        log = f'echo "$(basename "$0") $*" >> {self.log}'
        for name in ("systemctl", "kpackagetool5", "gdbus"):
            self.stub(name, log)
        self.stub("qdbus", log + "\ncat >/dev/null </dev/null")
        self.stub("kreadconfig5", f'case "$*" in *kdeglobals*) cat {self.home}/scheme;; *) cat {self.home}/theme;; esac')
        self.stub("plasma-apply-colorscheme", f'echo "colorscheme $1 DISPLAY=[$DISPLAY]" >> {self.log}\nprintf %s "$1" > {self.home}/scheme')
        self.stub("plasma-apply-desktoptheme", f'echo "desktoptheme $1" >> {self.log}\nprintf %s "$1" > {self.home}/theme')

    def write_look(self, scheme, theme):
        for name, value in (("scheme", scheme), ("theme", theme)):
            with open(os.path.join(self.home, name), "w") as f:
                f.write(value)

    def uninstall(self):
        env = {"PATH": self.bin + ":/usr/bin:/bin", "HOME": self.home, "DISPLAY": ":99",
               "XDG_STATE_HOME": os.path.join(self.home, "state"), "XDG_DATA_HOME": self.data,
               "XDG_CONFIG_HOME": os.path.join(self.home, "config")}
        out = subprocess.run(["bash", os.path.join(REPO, "uninstall.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        with open(self.log) as f:
            return f.read(), out.stdout

    def save(self, name, look):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump({"scheme": look[0], "theme": look[1]}, f)

    def test_restores_with_no_x_connection(self):
        self.save("reskin.json", OWN)
        calls, _ = self.uninstall()
        self.assertIn(f"colorscheme {OWN[0]} DISPLAY=[]", calls)
        self.assertIn(f"desktoptheme {OWN[1]}", calls)
        self.assertFalse(os.path.exists(self.scheme_file))
        self.assertFalse(os.path.exists(self.state))

    def test_lost_record_uses_the_last_seen(self):
        self.save("reskin-user.json", OWN)
        calls, _ = self.uninstall()
        self.assertIn(f"colorscheme {OWN[0]}", calls)
        self.assertFalse(os.path.exists(self.scheme_file))

    def test_keeps_the_colors_when_the_users_own_is_unknown(self):
        _, out = self.uninstall()
        self.assertIn("Could not confirm", out)
        self.assertTrue(os.path.exists(self.scheme_file), "KDE is using it")
        self.assertTrue(os.path.exists(self.state))

    def test_leaves_the_look_alone_when_not_in_a_takeover(self):
        self.write_look(*OWN)
        calls, _ = self.uninstall()
        self.assertNotIn("colorscheme", calls)
        self.assertFalse(os.path.exists(self.state))

    def test_only_desktops_still_on_the_plugin_are_restored(self):
        with open(os.path.join(REPO, "uninstall.sh")) as f:
            script = f.read()
        self.assertIn("if (d.wallpaperPlugin !== '$PLUGIN_ID') return;", script)


if __name__ == "__main__":
    unittest.main()
