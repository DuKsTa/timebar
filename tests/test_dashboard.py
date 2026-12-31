"""Tests for the dashboard's server. Run with: python3 -m unittest"""
import datetime as dt
import http.client
import json
import socket
import threading
import time
import unittest

import timing
from dashboard import server
from tests import test_timing

DAY = dt.date(2026, 3, 10)


class DashboardTest(test_timing.TimingTest):
    def add_at(self, hour, minute, seconds, domain, app="Safari", title="t", day=DAY, url=None):
        start = dt.datetime.combine(day, dt.time(hour, minute)).timestamp()
        self.db.execute("INSERT INTO sessions (start_ts, end_ts, app, domain, url, title) VALUES (?, ?, ?, ?, ?, ?)",
                        (start, start + seconds, app, domain, url, title))
        self.db.commit()

    def build(self, first=DAY, last=DAY):
        return server.build(self.db, first, last, timing.load_categories())


class BuildTest(DashboardTest):
    def test_empty_database(self):
        data = self.build()
        self.assertEqual((data["pulled"], data["focus"], data["average"], data["timeline"]), (0, None, None, []))
        json.dumps(data)

    def test_splits_time_by_hour_and_minute(self):
        self.add_at(9, 50, 1200, "github.com")
        data = self.build()
        self.assertEqual((data["hours"][9], data["hours"][10]), ({"productive": 600}, {"productive": 600}))
        self.assertEqual(data["timeline"][0]["runs"], [[590, 610, "productive"]])

    def test_a_minute_gets_its_main_category(self):
        self.add_at(9, 0, 20, "github.com")
        self.db.execute("UPDATE sessions SET end_ts = start_ts + 20")
        start = dt.datetime.combine(DAY, dt.time(9)).timestamp()
        self.db.execute("INSERT INTO sessions (start_ts, end_ts, app, domain) VALUES (?, ?, 'Safari', 'netflix.com')",
                        (start + 20, start + 60))
        self.assertEqual(self.build()["timeline"][0]["runs"], [[540, 541, "entertainment"]])

    def test_midnight_splits_between_days(self):
        self.add_at(23, 50, 1200, "github.com")
        tomorrow = DAY + dt.timedelta(days=1)
        both = self.build(DAY, tomorrow)
        self.assertEqual([day["totals"]["productive"] for day in both["days"]], [600, 600])
        self.assertEqual((both["totals"]["productive"], both["sessions"]), (1200, 1))
        self.assertEqual(self.build(tomorrow, tomorrow)["totals"]["productive"], 600)

    def test_browser_time_is_split_by_category(self):
        self.add_at(9, 0, 300, "github.com")
        self.add_at(9, 5, 100, "netflix.com")
        self.add_at(9, 10, 50, "example.com")
        data = self.build()
        self.assertEqual(data["apps"], [{"name": "Safari", "secs": 450, "unsorted": False,
                                         "by": {"productive": 300, "entertainment": 100, "neutral": 50}}])
        self.assertEqual(data["unsorted"], [("example.com", 50)])
        self.assertEqual([site["unsorted"] for site in data["sites"]], [False, False, True])

    def test_youtube_is_one_site_with_its_channels_inside(self):
        self.db.execute("INSERT INTO youtube_videos VALUES ('abc123', 'T', 'Some Channel')")
        self.add_at(9, 0, 60, "youtube.com", url=test_timing.VIDEO)
        self.add_at(9, 5, 30, "m.youtube.com", url="https://m.youtube.com/")
        site, = self.build()["sites"]
        self.assertEqual((site["name"], site["pages"]),
                         ("youtube.com", [("Some Channel", 60), ("YouTube (browsing)", 30)]))

    def test_log_has_the_category_of_what_pulled_you_away(self):
        self.add_at(9, 0, 300, "github.com")
        self.add_at(9, 5, 100, "netflix.com")
        session, = self.build()["log"]
        self.assertEqual((session["pulled_to"], session["pulled_category"]), ("netflix.com", "entertainment"))

    def test_compares_with_the_period_before(self):
        self.add_at(9, 0, 100, "github.com", day=DAY - dt.timedelta(days=1))
        self.add_at(9, 0, 300, "github.com")
        self.assertEqual(self.build()["previous"]["average"], 100)
        self.assertIsNone(self.build(DAY - dt.timedelta(days=1))["previous"])

    def test_range_is_cut_to_what_exists(self):
        self.add_at(9, 0, 300, "github.com")
        data = self.build(dt.date(2000, 1, 1), DAY)
        self.assertEqual((data["from"], data["to"], len(data["days"])), (DAY.isoformat(), DAY.isoformat(), 1))
        data = self.build(dt.date(2000, 1, 1), dt.date(2000, 1, 2))
        self.assertEqual(data["from"], data["to"])


class ServerTest(DashboardTest):
    def setUp(self):
        super().setUp()
        self.server = server.create(0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def get(self, path, host=None):
        connection = http.client.HTTPConnection(server.HOST, self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Host": host} if host else {})
        response = connection.getresponse()
        return response.status, response.read().decode()

    def test_serves_the_page_and_data(self):
        for path in ("/", "/dashboard.css", "/dashboard.js"):
            self.assertEqual(self.get(path)[0], 200)
        self.add_at(9, 0, 300, "github.com")
        status, body = self.get(f"/api/data?from={DAY}&to={DAY}")
        self.assertEqual((status, json.loads(body)["totals"]["productive"]), (200, 300))

    def test_only_serves_its_own_files(self):
        for path in ("/server.py", "/../timing.py", "/%2e%2e/timing.py", "/timing.db"):
            self.assertEqual(self.get(path)[0], 404)

    def test_other_host_names_are_refused(self):
        for host in ("evil.example", f"evil.example:{self.server.server_port}"):
            self.assertEqual(self.get("/api/data", host)[0], 403)

    def test_only_this_mac_can_connect(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_mistakes_are_explained(self):
        self.assertEqual(self.get("/api/data?from=soon")[0], 400)
        with open(timing.CATEGORIES_PATH, "w") as f:
            f.write("{,}")
        status, body = self.get("/api/data")
        self.assertEqual(status, 500)
        self.assertIn("categories.json", json.loads(body)["error"])

    def test_uses_another_port_if_its_own_is_taken(self):
        other = server.create(self.server.server_port)
        self.addCleanup(other.server_close)
        self.assertNotEqual(other.server_port, self.server.server_port)


class LifetimeTest(DashboardTest):
    """The server that Open Dashboard starts runs for as long as a page is open."""

    def setUp(self):
        super().setUp()
        self.patch(server, "PORT", 0)
        self.patch(server, "OPENING_SECONDS", 30)
        self.patch(server, "CLOSED_SECONDS", 0.3)
        self.patch(server, "running", None)

    def open_page(self):
        page = socket.create_connection((server.HOST, server.running.server_port), timeout=5)
        self.addCleanup(page.close)
        page.sendall(f"GET /api/open HTTP/1.1\r\nHost: {server.HOST}:{server.running.server_port}\r\n\r\n".encode())
        self.assertIn(b"200", page.recv(1024))
        return page

    def is_up(self):
        try:
            socket.create_connection((server.HOST, self.port), timeout=5).close()
            return True
        except ConnectionRefusedError:
            return False

    def start(self):
        url = server.start()
        self.port = server.running.server_port
        return url

    def assert_stops(self):
        deadline = time.monotonic() + 5
        while self.is_up() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.is_up())

    def test_stops_when_the_page_is_closed(self):
        self.start()
        page = self.open_page()
        time.sleep(1)
        self.assertTrue(self.is_up())
        page.close()
        self.assert_stops()

    def test_stops_when_the_last_of_several_pages_is_closed(self):
        self.start()
        first, second = self.open_page(), self.open_page()
        first.close()
        time.sleep(1)
        self.assertTrue(self.is_up())
        second.close()
        self.assert_stops()

    def test_reloading_does_not_stop_it(self):
        self.start()
        self.open_page().close()
        time.sleep(0.1)
        self.open_page()
        time.sleep(1)
        self.assertTrue(self.is_up())

    def test_stops_if_the_page_never_opens(self):
        self.patch(server, "OPENING_SECONDS", 0.6)
        self.start()
        self.assert_stops()

    def test_opening_it_again(self):
        self.patch(server, "OPENING_SECONDS", 0.6)
        url = self.start()
        page = self.open_page()
        self.assertEqual(self.start(), url)  # still running, so it's the same one
        page.close()
        self.assert_stops()
        self.start()
        self.open_page()
        self.assertTrue(self.is_up())
