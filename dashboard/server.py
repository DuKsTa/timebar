"""The TimeBar dashboard: a small web server that only this Mac can reach.

The menu bar app starts it when you choose Open Dashboard, and it stops when you close the page.
To run it on its own, until you press Ctrl-C:

  python3 -m dashboard.server        (from the folder that has timing.py in it)

/          the page (index.html, dashboard.css and dashboard.js)
/api/data  everything the page shows, as JSON. ?from=2026-12-01&to=2026-12-07, both included
/api/open  a connection that each page keeps open, so that the server knows when it's closed
"""
import datetime as dt
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import timing

# Not "localhost": that's usually in the productive list, and looking at your stats isn't work.
HOST = "127.0.0.1"
PORT = 8737  # if it's taken, any free port will do
OPENING_SECONDS = 30  # how long the browser gets to open the page
CLOSED_SECONDS = 3  # reloading closes the page too, so wait this long for it to come back
FOLDER = os.path.dirname(os.path.abspath(__file__))
FILES = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
}
TIMELINE_DAYS = 31  # more rows than this can't be read
TOP_NAMES = 15
TOP_PAGES = 10


def day_start(day):
    return dt.datetime.combine(day, dt.time()).timestamp()


def session_stats(log):
    """The numbers the menu shows for a list of sessions."""
    productive = sum(s["secs"] for s in log)
    return {
        "sessions": len(log),
        "average": productive / len(log) if log else None,
        "longest": max((s["secs"] for s in log), default=0),
        "pulled": sum(s["pulled_to"] is not None for s in log),
    }


def period_stats(db, since, until, lookup):
    totals = timing.category_totals(timing.focus_items(db, since, until, lookup))
    return {"totals": totals, "focus": timing.focus_score(totals),
            **session_stats(timing.session_log(db, since, until, lookup))}


def runs(minutes):
    """Turn {minute of day: {category: secs}} into [[first minute, end minute, main category]]."""
    result = []
    for minute, totals in sorted(minutes.items()):
        category = max(totals, key=totals.get)
        if result and result[-1][1] == minute and result[-1][2] == category:
            result[-1][1] = minute + 1
        else:
            result.append([minute, minute + 1, category])
    return result


def add(totals, category, secs):
    totals[category] = totals.get(category, 0) + secs


def ranked(groups):
    """The names with the most time, longest first."""
    result = [{"name": name, "secs": sum(g["by"].values()), **g} for name, g in groups.items()]
    return sorted(result, key=lambda g: -g["secs"])[:TOP_NAMES]


def build(db, first_day, last_day, lookup):
    """Everything the page shows for the days from `first_day` to `last_day`."""
    now = time.time()
    today = dt.date.fromtimestamp(now)
    oldest = db.execute("SELECT MIN(start_ts) FROM sessions").fetchone()[0]
    oldest_day = dt.date.fromtimestamp(oldest) if oldest else today
    last_day = max(min(last_day, today), oldest_day)
    first_day = min(max(first_day, oldest_day), last_day)
    day_list = [first_day + dt.timedelta(days=n) for n in range((last_day - first_day).days + 1)]
    since, until = day_start(first_day), min(day_start(last_day + dt.timedelta(days=1)), now)

    channels = dict(db.execute("SELECT video_id, channel FROM youtube_videos"))
    rows = db.execute(f"""SELECT app, domain, url, title, MAX(start_ts, :since), MIN(end_ts, :until)
        FROM sessions WHERE {timing.IN_RANGE} ORDER BY start_ts, id""", {"since": since, "until": until})
    apps, sites, hours = {}, {}, [{} for _ in range(24)]
    minutes = {day: {} for day in day_list}
    categories, unsorted = {}, {}
    for app, domain, url, title, start, end in rows:
        name, category = timing.categorize(app, domain, url, channels, lookup)
        if category is None:
            add(unsorted, name, end - start)
        shown = categories[name] = category or "neutral"
        group = apps.setdefault(app, {"by": {}, "unsorted": False})
        add(group["by"], shown, end - start)
        group["unsorted"] = group["unsorted"] or (category is None and not domain)
        if domain:
            # All of YouTube is one site here. Its channels are listed inside it, like the pages of other sites.
            youtube = domain in timing.YOUTUBE_DOMAINS
            site = sites.setdefault("youtube.com" if youtube else domain, {"by": {}, "pages": {}, "unsorted": False})
            add(site["by"], shown, end - start)
            page = name.replace("YouTube: ", "", 1) if youtube else title or url or "(no title)"
            add(site["pages"], page, end - start)
            site["unsorted"] = site["unsorted"] or category is None
        while start < end:  # split at every minute
            cut = min(end, (start // 60 + 1) * 60)
            clock = dt.datetime.fromtimestamp(start)
            add(minutes[clock.date()].setdefault(clock.hour * 60 + clock.minute, {}), shown, cut - start)
            add(hours[clock.hour], shown, cut - start)
            start = cut

    top_sites = ranked(sites)
    for site in top_sites:
        site["pages"] = sorted(site["pages"].items(), key=lambda page: -page[1])[:TOP_PAGES]

    days = []
    for day in day_list:
        end = min(day_start(day + dt.timedelta(days=1)), now)
        days.append({"date": day.isoformat(), **period_stats(db, day_start(day), end, lookup)})

    log = timing.session_log(db, since, until, lookup)
    for session in log:
        session["work"] = sorted(session["work"].items(), key=lambda item: -item[1])[:5]
        session["pulled_category"] = categories.get(session["pulled_to"])

    previous = None
    if first_day > oldest_day:
        previous = period_stats(db, day_start(first_day - dt.timedelta(days=len(day_list))), since, lookup)

    return {
        "from": first_day.isoformat(), "to": last_day.isoformat(),
        "today": today.isoformat(), "oldest": oldest_day.isoformat(),
        **period_stats(db, since, until, lookup),
        "unsorted": sorted(unsorted.items(), key=lambda item: -item[1]),
        "previous": previous,
        "days": days,
        "hours": hours,
        "timeline": [{"date": day.isoformat(), "start": day_start(day), "runs": runs(minutes[day])}
                     for day in day_list if minutes[day]][-TIMELINE_DAYS:],
        "apps": ranked(apps),
        "sites": top_sites,
        "log": log,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # A website could point its own domain name at this Mac to read your history. Its name gives it away.
        if self.headers.get("Host") != f"{HOST}:{self.server.server_port}":
            self.reply(403, "text/plain", b"Forbidden")
            return
        url = urlparse(self.path)
        if url.path == "/api/data":
            self.send_data(parse_qs(url.query))
        elif url.path == "/api/open":
            self.wait_until_closed()
        elif url.path in FILES:
            name, kind = FILES[url.path]
            with open(os.path.join(FOLDER, name), "rb") as f:
                self.reply(200, kind, f.read())
        else:
            self.reply(404, "text/plain", b"Not found")

    def wait_until_closed(self):
        self.server.page_opened()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while self.connection.recv(1024):  # the page never sends anything: this returns when it's gone
                pass
        except OSError:
            pass
        finally:
            self.server.page_closed()

    def send_data(self, query):
        today = dt.date.today().isoformat()
        try:
            first_day, last_day = (dt.date.fromisoformat(query.get(key, [today])[0]) for key in ("from", "to"))
        except ValueError:
            self.send_json(400, {"error": "Dates must look like 2026-12-31."})
            return
        try:
            lookup = timing.load_categories()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.send_json(500, {"error": f"There's a mistake in categories.json: {e}"})
            return
        try:
            with closing(timing.connect()) as db:
                data = build(db, first_day, last_day, lookup)
        except sqlite3.Error as e:
            self.send_json(500, {"error": f"Couldn't read your history: {e}"})
            return
        self.send_json(200, data)

    def send_json(self, status, data):
        self.reply(status, "application/json", json.dumps(data).encode())

    def reply(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src data:; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass  # the page loads often enough to fill the log


class Server(ThreadingHTTPServer):
    """Counts the pages that are open. With `auto_stop`, it shuts down once there are none left."""

    def __init__(self, address, auto_stop):
        super().__init__(address, Handler)
        self.auto_stop = auto_stop
        self.lock = threading.Lock()
        self.pages = 0
        self.stop_at = 0
        self.stopped = False

    def page_opened(self):
        with self.lock:
            self.pages += 1
            self.stop_at = 0  # it's here, so there's nothing left to wait for

    def page_closed(self):
        with self.lock:
            self.pages -= 1
        self.wait_for_page(CLOSED_SECONDS)

    def wait_for_page(self, seconds):
        """Stay up for at least this long, even without a page. Return False if it's already too late."""
        with self.lock:
            if self.stopped:
                return False
            self.stop_at = max(self.stop_at, time.monotonic() + seconds)
        if self.auto_stop:
            timer = threading.Timer(seconds, self.stop_if_unused)
            timer.daemon = True
            timer.start()
        return True

    def stop_if_unused(self):
        with self.lock:
            if self.stopped or self.pages or time.monotonic() < self.stop_at:
                return
            self.stopped = True
        self.shutdown()
        self.server_close()


def create(port=PORT, auto_stop=False):
    try:
        return Server((HOST, port), auto_stop)
    except OSError:
        return Server((HOST, 0), auto_stop)


def url_of(server):
    return f"http://{HOST}:{server.server_port}/"


running = None  # the server that start() made last


def start():
    """Make sure the dashboard is running, and return its address. It stops when its last page is closed."""
    global running
    if not (running and running.wait_for_page(OPENING_SECONDS)):
        running = create(auto_stop=True)
        threading.Thread(target=running.serve_forever, daemon=True).start()
        running.wait_for_page(OPENING_SECONDS)
    return url_of(running)


if __name__ == "__main__":
    server = create()
    print(f"Dashboard: {url_of(server)}  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
