"""Tests for timing.py. Run with: python3 -m unittest

Everything runs in a temporary folder with a fake clock, a fake browser and no network.
"""
import contextlib
import datetime as dt
import io
import json
import os
import queue
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest import mock

import timing

GITHUB = "https://github.com/a"
VIDEO = "https://www.youtube.com/watch?v=abc123"
real_connect = timing.connect


class Stop(Exception):
    """Ends the tracker's endless loop."""


class FakeMac:
    """Stands in for the `time` module and for the commands timing.py runs."""
    CLOCK_UPTIME_RAW = time.CLOCK_UPTIME_RAW

    def __init__(self, **state):
        self.wall, self.uptime = 1_800_000_000.0, 1000.0
        self.app, self.url, self.title = "Google Chrome", GITHUB, "A"
        self.browser_seconds = 0.1  # how long the browser takes to answer
        self.idle = 0
        self.locked = False
        self.__dict__.update(state)

    def time(self):
        return self.wall

    def clock_gettime(self, _clock):
        return self.uptime

    def sleep(self, seconds):
        self.wall += seconds
        self.uptime += seconds

    def run(self, cmd, timeout=3):
        if cmd[0] == "osascript":
            self.sleep(min(self.browser_seconds, timeout))
            return "" if self.browser_seconds > timeout else f"normal\n{self.url}\n{self.title}".strip()
        if cmd[0] == "lsappinfo":
            return f'"LSDisplayName"="{self.app}"'
        if "IOHIDSystem" in cmd:
            return f'"HIDIdleTime" = {int(self.idle * 1e9)}'
        if "Root" in cmd:
            return "<key>IOConsoleLocked</key><true/>" if self.locked else ""
        return ""


class TimingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, file in (("DB_PATH", "timing.db"), ("LOCK_PATH", "tracker.lock"),
                           ("PAUSE_FLAG", "paused"), ("CATEGORIES_PATH", "categories.json")):
            self.patch(timing, name, os.path.join(tmp.name, file), create=True)
        self.patch(timing, "DATA_DIR", tmp.name)
        self.patch(timing, "browser_quiet_until", 0.0)
        self.patch(timing.urllib.request, "urlopen", mock.Mock(side_effect=OSError("no network in tests")))
        with open(timing.CATEGORIES_PATH, "w") as f:
            json.dump({"productive": {"sites": ["github.com"]}, "entertainment": {"sites": ["netflix.com"]}}, f)
        self.db = self.connect()

    def patch(self, target, name, new, **kwargs):
        patcher = mock.patch.object(target, name, new, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self):
        db = real_connect()
        self.addCleanup(db.close)
        return db

    def track(self, mac, *steps):
        """Run the tracker through (seconds, {what changes on the Mac first}) steps. Return the queued lookups."""
        steps, ends, queued = list(steps), [mac.wall], []

        def run(cmd, timeout=3):
            while mac.wall >= ends[0]:
                if not steps:
                    raise Stop
                seconds, changes = steps.pop(0)
                asleep = changes.pop("asleep", 0)
                mac.wall += asleep  # the uptime clock stops during sleep
                mac.__dict__.update(changes)
                ends[0] = mac.wall + seconds
            return mac.run(cmd, timeout)

        with warnings.catch_warnings(), \
                mock.patch.object(timing, "time", mac), mock.patch.object(timing, "run", run), \
                mock.patch.object(timing, "connect", self.connect), \
                mock.patch.object(timing, "youtube_worker", queued.append, create=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(Stop):
            # Stopping the endless loop leaves its lock file to the garbage collector.
            warnings.simplefilter("ignore", ResourceWarning)
            timing.track(None)
        return [queued[0].get() for _ in range(queued[0].qsize())] if queued else []

    def add(self, seconds, url, title="t", ago=60, app="Google Chrome"):
        end = time.time() - ago
        self.db.execute("INSERT INTO sessions (start_ts, end_ts, app, domain, url, title) VALUES (?, ?, ?, ?, ?, ?)",
                        (end - seconds, end, app, timing.domain_of(url), url, title))
        self.db.commit()

    def seconds(self, where="1"):
        return self.db.execute(f"SELECT COALESCE(SUM(end_ts - start_ts), 0) FROM sessions WHERE {where}").fetchone()[0]

    def column(self, name):
        return [row[0] for row in self.db.execute(f"SELECT {name} FROM sessions ORDER BY id")]

    def report(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["timing.py", "report", *args]), \
                mock.patch.object(timing, "connect", self.connect), contextlib.redirect_stdout(out):
            timing.main()
        return out.getvalue()


class TrackerTest(TimingTest):
    def test_records_all_the_time_spent(self):
        self.track(FakeMac(), (600, {}))
        self.assertAlmostEqual(self.seconds(), 600, delta=5)
        self.assertEqual(self.column("domain"), ["github.com"])

    def test_slow_browser_still_counts(self):
        self.track(FakeMac(browser_seconds=2.5), (600, {}))
        self.assertAlmostEqual(self.seconds("domain = 'github.com'"), 600, delta=5)

    def test_browser_that_never_answers_counts_as_the_app(self):
        self.track(FakeMac(browser_seconds=9), (600, {}))
        self.assertAlmostEqual(self.seconds("app = 'Google Chrome' AND domain IS NULL"), 600, delta=5)

    def test_switching_app_while_browser_is_slow(self):
        self.track(FakeMac(browser_seconds=2.5), (100, {}), (100, {"app": "Code"}))
        self.assertAlmostEqual(self.seconds("app = 'Google Chrome'"), 100, delta=5)
        self.assertAlmostEqual(self.seconds("app = 'Code'"), 100, delta=5)

    def test_failing_youtube_lookup_does_not_lose_time(self):
        mac = FakeMac(url=VIDEO)

        def urlopen(*_args, **_kwargs):
            mac.sleep(5)
            raise OSError("timed out")

        with mock.patch.object(timing.urllib.request, "urlopen", urlopen):
            queued = self.track(mac, (600, {}))
        self.assertAlmostEqual(self.seconds("domain = 'youtube.com'"), 600, delta=5)
        self.assertEqual(queued, [VIDEO])

    def test_sleep_is_not_counted(self):
        self.track(FakeMac(), (100, {}), (100, {"asleep": 3600}))
        self.assertAlmostEqual(self.seconds(), 200, delta=15)

    def test_short_sleep_is_not_counted(self):
        self.track(FakeMac(), (100, {}), (100, {"asleep": 10}))
        self.assertLess(self.seconds(), 200)

    def test_idle_and_locked_are_not_counted(self):
        self.track(FakeMac(), (100, {}), (600, {"idle": 500}), (100, {"idle": 0}), (600, {"locked": True}))
        self.assertAlmostEqual(self.seconds(), 200, delta=10)

    def test_idle_is_not_counted_with_a_slow_browser(self):
        self.track(FakeMac(browser_seconds=2.5, idle=500), (600, {}))
        self.assertEqual(self.seconds(), 0)

    def test_page_without_a_title_keeps_its_site(self):
        self.track(FakeMac(title=""), (10, {}))
        self.assertEqual(self.column("domain"), ["github.com"])

    def test_title_survives_a_reload(self):
        self.track(FakeMac(title="Real title"), (10, {}), (10, {"title": ""}))
        self.assertEqual(self.column("title"), ["Real title"])

    def test_tokens_are_not_stored(self):
        self.track(FakeMac(url="https://me:hunter2@example.com/login?token=SECRET1#access_token=SECRET2"), (10, {}))
        self.assertEqual(self.column("url"), ["https://example.com/login"])

    def test_pages_that_differ_only_in_the_query_stay_separate(self):
        self.track(FakeMac(url="https://news.example/item?id=1", title="One"), (50, {}),
                   (50, {"url": "https://news.example/item?id=2", "title": "Two"}))
        self.assertEqual(self.column("title"), ["One", "Two"])

    def test_only_one_tracker_can_run(self):
        first = timing.claim_tracker_lock()
        with self.assertRaises(SystemExit) as stopped:
            self.track(FakeMac(), (10, {}))
        self.assertIn("already running", str(stopped.exception))
        self.assertEqual(self.column("id"), [])
        first.close()
        self.track(FakeMac(), (10, {}))
        self.assertEqual(len(self.column("id")), 1)


class CleanUrlTest(unittest.TestCase):
    def test_clean_url(self):
        for url, expected in {
            None: None,
            "https://github.com/a/b": "https://github.com/a/b",
            "https://a.com:8443/cb?code=1&state=2": "https://a.com:8443/cb",
            "https://a.com/x;jsessionid=9": "https://a.com/x",
            "https://a.com/#access_token=1": "https://a.com/",
            "https://www.youtube.com/watch?list=L&v=abc123&t=9s": VIDEO,
            "https://youtu.be/abc123?si=tracking": "https://youtu.be/abc123",
            "https://www.youtube.com/shorts/abc123?x=1": "https://www.youtube.com/shorts/abc123",
            "https://evil.example/watch?v=abc123": "https://evil.example/watch",
            "data:text/html,secret": "data:",
            "file:///Users/me/a.html?x=1": "file:///Users/me/a.html",
            "chrome://newtab/": "chrome://newtab/",
        }.items():
            with self.subTest(url=url):
                self.assertEqual(timing.clean_url(url), expected)
                self.assertEqual(timing.youtube_video_id(expected), timing.youtube_video_id(url))


class YouTubeLookupTest(TimingTest):
    def answer(self, *_args, **_kwargs):
        return io.BytesIO(json.dumps({"title": "T", "author_name": "C"}).encode())

    def test_backfill_does_not_keep_the_database_locked(self):
        self.add(10, VIDEO + "1")
        self.add(10, VIDEO + "2")
        other = sqlite3.connect(timing.DB_PATH, timeout=0)
        self.addCleanup(other.close)

        def urlopen(*_args, **_kwargs):
            other.execute("UPDATE sessions SET title = 'written during a lookup'")
            other.commit()
            return self.answer()

        with mock.patch.object(timing.urllib.request, "urlopen", urlopen):
            timing.backfill_youtube(self.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM youtube_videos").fetchone()[0], 2)

    def run_worker(self, *urls):
        lookups = queue.SimpleQueue()
        for url in (*urls, None):
            lookups.put(url)
        thread = threading.Thread(target=timing.youtube_worker, args=(lookups,), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_worker_looks_up_missed_and_new_videos(self):
        self.add(10, VIDEO + "1")
        with mock.patch.object(timing.urllib.request, "urlopen", side_effect=self.answer):
            self.run_worker(VIDEO + "2")
        self.assertEqual({row[0] for row in self.db.execute("SELECT video_id FROM youtube_videos")},
                         {"abc1231", "abc1232"})

    def test_worker_does_not_retry_a_failure_straight_away(self):
        self.run_worker(VIDEO, VIDEO + "&t=5", VIDEO)
        self.assertEqual(timing.urllib.request.urlopen.call_count, 1)


class FocusSessionTest(TimingTest):
    WORK, FUN, NEUTRAL, IDLE = "github.com", "netflix.com", "example.com", None

    def sessions(self, *steps, since=0, until=10_000):
        """Lay (site, seconds) steps end to end from t=0 and return the focus sessions they make."""
        t = 0
        for domain, seconds in steps:
            if domain:
                self.db.execute("INSERT INTO sessions (start_ts, end_ts, app, domain) VALUES (?, ?, 'Safari', ?)",
                                (t, t + seconds, domain))
            t += seconds
        return timing.focus_sessions(self.db, since, until, timing.load_categories())

    def test_nothing_tracked(self):
        self.assertEqual(self.sessions(), ([], 0))
        self.assertEqual(timing.fmt_average([]), "–")

    def test_switching_between_productive_things_is_one_session(self):
        self.assertEqual(self.sessions(*[(self.WORK, 5), ("docs.github.com", 5)] * 60), ([600], 0))

    def test_a_glance_does_not_end_it(self):
        self.assertEqual(self.sessions((self.WORK, 300), (self.FUN, 30), (self.WORK, 300)), ([600], 0))

    def test_a_distraction_ends_it(self):
        self.assertEqual(self.sessions((self.WORK, 300), (self.FUN, 31), (self.WORK, 200)), ([300, 200], 1))

    def test_separate_glances_do_not_add_up(self):
        self.assertEqual(self.sessions(*[(self.WORK, 60), (self.FUN, 20)] * 5), ([300], 0))

    def test_flicking_back_and_forth_adds_up(self):
        self.assertEqual(self.sessions((self.WORK, 300), (self.FUN, 20), (self.WORK, 5), (self.FUN, 20)), ([305], 1))

    def test_a_neutral_page_does_not_hide_a_distraction(self):
        self.assertEqual(self.sessions((self.WORK, 300), (self.FUN, 20), (self.NEUTRAL, 5), (self.FUN, 20)),
                         ([300], 1))

    def test_one_long_distraction_counts_once(self):
        self.assertEqual(self.sessions((self.WORK, 60), (self.FUN, 600), (self.NEUTRAL, 5), (self.FUN, 600)),
                         ([60], 1))

    def test_time_away_ends_it_without_counting_as_pulled_away(self):
        for away in (self.IDLE, self.NEUTRAL):
            for seconds, expected in ((300, [120]), (301, [60, 60])):
                with self.subTest(away=away, seconds=seconds):
                    self.db.execute("DELETE FROM sessions")
                    self.assertEqual(self.sessions((self.WORK, 60), (away, seconds), (self.WORK, 60)), (expected, 0))

    def log(self, *steps):
        self.sessions(*steps)
        return timing.session_log(self.db, 0, 10_000, timing.load_categories())

    def test_log_says_what_ended_a_session(self):
        first, second = self.log((self.WORK, 60), ("docs.github.com", 40), (self.FUN, 90), (self.NEUTRAL, 5),
                                 (self.FUN, 10), (self.WORK, 20))
        self.assertEqual(first, {"start": 0, "end": 100, "secs": 100, "work": {self.WORK: 60, "docs.github.com": 40},
                                 "last": "docs.github.com", "pulled_to": self.FUN, "distracted": 100})
        self.assertEqual((second["start"], second["pulled_to"], second["distracted"]), (205, None, 0))

    def test_log_blames_what_used_up_the_limit(self):
        with open(timing.CATEGORIES_PATH, "w") as f:
            json.dump({"productive": {"sites": [self.WORK]}, "social": {"sites": ["x.com", "reddit.com"]}}, f)
        session, = self.log((self.WORK, 60), ("reddit.com", 2), ("x.com", 25), ("reddit.com", 600))
        self.assertEqual(session["pulled_to"], "x.com")

    def test_cut_to_the_time_range(self):
        self.assertEqual(self.sessions((self.WORK, 1000), since=100, until=400), ([300], 0))

    def test_report(self):
        self.add(600, GITHUB)
        out = self.report("--focus", "--days", "2")
        self.assertIn("Sessions — average 10m, longest 10m, pulled away 0×", out)


class DateReportTest(TimingTest):
    """Reports on fixed days: Tuesday 10 and Wednesday 11 March 2026."""

    def add_at(self, day, hour, minute, *steps):
        t = dt.datetime(2026, 3, day, hour, minute).timestamp()
        for domain, seconds in steps:
            self.db.execute("INSERT INTO sessions (start_ts, end_ts, app, domain) VALUES (?, ?, 'Safari', ?)",
                            (t, t + seconds, domain))
            t += seconds
        self.db.commit()

    def days(self, first, last, *args):
        return self.report("--from", f"2026-03-{first}", "--to", f"2026-03-{last}", *args)

    def test_dates(self):
        self.add_at(10, 9, 0, ("github.com", 600))
        self.add_at(11, 9, 0, ("github.com", 1200))
        self.assertIn("Tue 10 Mar 2026 — 10m active", self.days(10, 10))
        self.assertIn("10 Mar 2026 – 11 Mar 2026 — 30m active", self.days(10, 11))
        self.assertIn("Wed 11 Mar 2026 — 20m active", self.report("--to", "2026-03-11"))
        self.assertIn("nothing tracked", self.days(12, 12))
        daily = self.days(10, 11, "--focus")
        self.assertLess(daily.index("Wed 11 Mar  100%"), daily.index("Tue 10 Mar  100%"))

    def test_bad_dates_are_refused(self):
        for args in (["--from", "yesterday"], ["--from", "2026-03-11", "--to", "2026-03-10"],
                     ["--days", "2", "--to", "2026-03-10"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.report(*args)

    def test_sessions(self):
        self.add_at(10, 9, 0, ("github.com", 600), ("netflix.com", 60), ("github.com", 30), ("netflix.com", 120))
        self.add_at(11, 9, 0, ("github.com", 120))
        out = self.days(10, 11, "--sessions")
        self.assertIn("3 focus sessions, average 4m, longest 10m", out)
        self.assertIn("Pulled away 2× (–", out)  # too little work for a rate
        for row in (r"netflix.com +2× +100% +1 +2× on Tue 10 Mar +1m", r"github.com → netflix.com +2× +100% +1 +2× on",
                    r"under 1m +1× +50%", r"5m to 15m +1× +50%", r"Tue 10 Mar 09:00–09:10 +10m  github.com  \[pulled away to netflix.com from "
                    r"github.com, gone 1m\]", r"Wed 11 Mar 09:00–09:02 +2m  github.com  \[time away\]"):
            self.assertRegex(out, row)
        self.assertIn("(2 of 2)", out)  # the 30-second one is left out

    def test_sessions_without_being_pulled_away(self):
        self.add_at(10, 9, 0, ("github.com", 1800))
        out = self.days(10, 10, "--sessions")
        self.assertIn("Pulled away 0× (0.0 per productive hour)", out)
        self.assertNotIn("What pulled you away", out)

    def test_hours(self):
        self.add_at(10, 9, 30, ("github.com", 1800), ("netflix.com", 1800))  # pulled away at 10:00 exactly
        self.add_at(11, 9, 30, ("github.com", 600), ("netflix.com", 60), ("github.com", 60), ("netflix.com", 60))
        out = self.days(10, 11, "--hours")
        self.assertRegex(out, r"09:00 +43m +41m +95% +3× +4\.4 +2× on Wed 11 Mar")
        self.assertRegex(out, r"10:00 +30m +0m +0% +0× +– +–")

    def test_hours_add_up(self):
        self.add_at(10, 8, 59, ("github.com", 7300), ("netflix.com", 4000), ("example.com", 500))
        since, until = timing.date_range(dt.date(2026, 3, 10), dt.date(2026, 3, 10))
        lookup = timing.load_categories()
        hours = [totals for totals, _ in timing.hourly(self.db, since, until, lookup).values()]
        for category, secs in timing.category_totals(timing.focus_items(self.db, since, until, lookup)).items():
            self.assertAlmostEqual(sum(totals[category] for totals in hours), secs, places=3)


class ReportTest(TimingTest):
    def test_zero_length_sessions(self):
        self.add(5, GITHUB)
        self.add(0, "https://netflix.com/")
        self.assertIn("netflix.com", self.report("--focus", "--days", "2"))
        self.assertIn("0m", self.report("--site", "netflix.com", "--days", "2"))

    def test_totals_include_rows_that_are_not_shown(self):
        for i in range(4):
            self.add(600, f"{VIDEO}{i}", ago=60 + 600 * i)
            self.db.execute("INSERT INTO youtube_videos VALUES (?, 'T', ?)", (f"abc123{i}", f"Channel {i}"))
        self.db.commit()
        for i in range(4):
            self.add(600, f"{GITHUB}{i}", title=f"Page {i}", ago=60 + 600 * i)
        for args in (["--youtube"], ["--site", "github.com"]):
            with self.subTest(args=args):
                out = self.report(*args, "--days", "2", "--top", "2")
                self.assertIn("— 40m", out.splitlines()[0])
                self.assertLessEqual(out.count("Channel ") + out.count("Page "), 4)
