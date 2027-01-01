#!/usr/bin/env python3
"""A tiny personal time tracker for macOS.

Polls the frontmost app every few seconds. When it's a browser, it also records
the active tab's URL, so you can see which websites take up your time.
Everything stays local in a SQLite database.

  timing.py track                 run the tracker (normally started by launchd)
  timing.py now                   show what the tracker sees right now
  timing.py report [--days N]     summary of apps and websites
  timing.py report --site X       top pages within one website
  timing.py report --youtube      top YouTube channels and videos
  timing.py report --focus        productive vs distracting time, by category and day
  timing.py report --sessions     focus sessions, and what pulled you away from them
  timing.py report --hours        the same by hour of the day

Every report takes --days N, or --from and --to with dates like 2026-12-31.
"""
import argparse
import datetime as dt
import fcntl
import os
import queue
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import json
import urllib.request
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse

DATA_DIR = os.path.expanduser("~/Library/Application Support/timingapp")
DB_PATH = os.path.join(DATA_DIR, "timing.db")
CATEGORIES_PATH = os.path.join(DATA_DIR, "categories.json")
PAUSE_FLAG = os.path.join(DATA_DIR, "paused")  # created by the menu bar app's Pause button
LOCK_PATH = os.path.join(DATA_DIR, "tracker.lock")  # held by the running tracker, so there's only ever one
POLL_SECONDS = 1
IDLE_SECONDS = 120  # stop counting after this long without keyboard/mouse input
GAP_SECONDS = 15  # longer gaps (sleep, idle) start a new session
UNLOCK_GRACE_SECONDS = 5  # wait this long after unlock/wake so browsers can redraw first
SLOW_BROWSER_SECONDS = 2  # a browser slower than this to answer gets left alone for a while
SLOW_BROWSER_BACKOFF = 10
LOOKUP_RETRY_SECONDS = 600  # wait this long before looking up a YouTube video again after a failure
GLANCE_SECONDS = 30  # a distraction this short doesn't end a focus session
AWAY_SECONDS = 300  # this long without anything productive does, even if you weren't distracted

browser_quiet_until = 0.0  # don't send browsers Apple Events before this time (slow-browser backoff)

_CHROMIUM = '''tell application "{app}"
    if (count of windows) = 0 then return ""
    set w to front window
    return (mode of w) & linefeed & (URL of active tab of w) & linefeed & (title of active tab of w)
end tell'''

BROWSER_SCRIPTS = {
    "Google Chrome": _CHROMIUM.format(app="Google Chrome"),
    "Brave Browser": _CHROMIUM.format(app="Brave Browser"),
    "Microsoft Edge": _CHROMIUM.format(app="Microsoft Edge"),
    "Safari": '''tell application "Safari"
    if (count of documents) = 0 then return ""
    return "normal" & linefeed & (URL of front document) & linefeed & (name of front document)
end tell''',
}

IGNORED_APPS = {"loginwindow", "ScreenSaverEngine"}


def run(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except subprocess.TimeoutExpired:
        return ""


def frontmost_app():
    info = run(["lsappinfo", "info", "-only", "name", run(["lsappinfo", "front"])])
    m = re.search(r'"LSDisplayName"="(.*)"', info)
    return m.group(1) if m else None


def screen_locked():
    return bool(re.search(r"<key>IOConsoleLocked</key>\s*<true/>", run(["ioreg", "-n", "Root", "-d1", "-a"])))


def quiet_browsers(seconds):
    global browser_quiet_until
    browser_quiet_until = max(browser_quiet_until, time.time() + seconds)


def idle_seconds():
    m = re.search(r'"HIDIdleTime" = (\d+)', run(["ioreg", "-c", "IOHIDSystem", "-d", "4"]))
    return int(m.group(1)) / 1e9 if m else 0


# Power assertions apps hold while playing media. Chrome uses "NoDisplaySleepAssertion"
# ("Video Wake Lock") and "NoIdleSleepAssertion" ("Playing audio"); others use the newer names.
MEDIA_ASSERTIONS = ("NoDisplaySleepAssertion", "PreventUserIdleDisplaySleep", "Video Wake Lock", "Playing audio")


def video_playing(app):
    """True if `app` is playing video or audio, so the user is watching even without input."""
    return any(any(a in line for a in MEDIA_ASSERTIONS) and (f"({app}" in line or "WebKit" in line)
               for line in run(["pmset", "-g", "assertions"]).splitlines())


def domain_of(url):
    parsed = urlparse(url)
    if parsed.scheme == "file":
        return "(local file)"
    host = parsed.hostname or parsed.scheme or "(unknown)"
    return host[4:] if host.startswith("www.") else host


def clean_url(url):
    """The part of a URL that's safe to store.

    Query strings, fragments and logins can hold access tokens, so they're dropped.
    The exception is the video ID in a YouTube link, which the reports need.
    """
    if not url:
        return url
    parsed = urlparse(url)
    if parsed.scheme == "data":
        return "data:"  # the rest is the page itself
    vid = youtube_video_id(url) if parsed.path == "/watch" else None
    return urlunparse((parsed.scheme, parsed.netloc.rpartition("@")[2], parsed.path, "",
                       urlencode({"v": vid}) if vid else "", ""))


def sample(db, last=None):
    """Return (app, domain, url, title) for the current moment, or None if idle/paused.

    `last` is the previous sample if it's still going on. It's repeated while a slow browser is left alone.
    The URL is the full one: pass it through clean_url() before storing it.
    """
    if os.path.exists(PAUSE_FLAG):
        return None
    app = frontmost_app()
    if not app or app in IGNORED_APPS:
        return None
    idle = idle_seconds() > IDLE_SECONDS
    if idle and not video_playing(app):
        return None
    script = BROWSER_SCRIPTS.get(app)
    if not script:
        return app, None, None, None
    if time.time() < browser_quiet_until:
        # We can't ask yet, but the time still counts. Assume the page hasn't changed.
        if last and last[0] == app:
            return last
        return None if idle else (app, None, None, None)
    started = time.time()
    parts = run(["osascript", "-e", script]).split("\n", 2)
    if time.time() - started > SLOW_BROWSER_SECONDS:
        quiet_browsers(SLOW_BROWSER_BACKOFF)
    mode, url, title = (parts + ["", ""])[:3]  # the last line is missing if the page has no title
    if not url:
        return app, None, None, None
    title = title or None
    if mode == "incognito":
        return app, "(private)", None, None
    if is_background_music(db, url, title):
        # Playing it doesn't mean anyone is watching, so the normal idle limit applies.
        return None if idle else (app, "(background music)", url, title)
    return app, domain_of(url), url, title


def connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")  # lets the menu bar app read while we write
    db.execute("""CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY,
        start_ts REAL NOT NULL,
        end_ts REAL NOT NULL,
        app TEXT NOT NULL,
        domain TEXT,
        url TEXT,
        title TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS sessions_start ON sessions(start_ts)")
    db.execute("""CREATE TABLE IF NOT EXISTS youtube_videos (
        video_id TEXT PRIMARY KEY,
        title TEXT,
        channel TEXT)""")
    return db


# --- YouTube ---------------------------------------------------------------

YOUTUBE_DOMAINS = ("youtube.com", "m.youtube.com", "youtu.be")


def youtube_video_id(url):
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").removeprefix("www.")
    if host == "youtu.be":
        return parsed.path.strip("/") or None
    if host in YOUTUBE_DOMAINS:
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        if parsed.path.startswith("/shorts/"):
            return parsed.path.split("/")[2] or None
    return None


# Videos that are left running for the sound. They don't count as YouTube time.
BACKGROUND_CHANNELS = {"lofi girl"}  # lowercase; add your own here
BACKGROUND_TITLE = re.compile(
    r"\b(lo-?\s?fi|synthwave|chillhop|jazz|ambient)\b.*\bradio\b"
    r"|\b(beats|music) (to|for) (relax|study|chill|sleep|work|focus|cod(e|ing)|gam(e|ing))", re.I)


def is_background_music(db, url, title):
    vid = youtube_video_id(url)
    if not vid:
        return False
    if BACKGROUND_TITLE.search(title or ""):
        return True
    row = db.execute("SELECT channel FROM youtube_videos WHERE video_id = ?", (vid,)).fetchone()
    return bool(row and (row[0] or "").lower() in BACKGROUND_CHANNELS)


def clean_youtube_title(title):
    title = re.sub(r"^\(\d+\)\s*", "", title or "")  # "(3) Video" notification count
    return title.removesuffix(" - YouTube")


def cache_youtube_video(db, url):
    """Look up a video's channel via YouTube's public oEmbed endpoint, once per video.

    Returns False if the lookup failed. This can take seconds, so the tracking loop must not call it.
    """
    vid = youtube_video_id(url)
    if not vid or db.execute("SELECT 1 FROM youtube_videos WHERE video_id = ?", (vid,)).fetchone():
        return True
    oembed = "https://www.youtube.com/oembed?format=json&url=" + quote(f"https://www.youtube.com/watch?v={vid}")
    try:
        with urllib.request.urlopen(oembed, timeout=5) as resp:
            info = json.load(resp)
    except Exception:
        return False  # offline or private video
    db.execute("INSERT OR REPLACE INTO youtube_videos VALUES (?, ?, ?)",
               (vid, info.get("title"), info.get("author_name")))
    db.commit()  # right away: waiting for the next lookup would keep the database locked
    return True


def watched_youtube_urls(db):
    return [url for (url,) in db.execute("""SELECT DISTINCT url FROM sessions
        WHERE domain IN ('youtube.com', 'm.youtube.com', 'youtu.be')""").fetchall()]


def backfill_youtube(db):
    """Look up channels for any watched videos that aren't cached yet."""
    for url in watched_youtube_urls(db):
        cache_youtube_video(db, url)


def youtube_worker(urls):
    """Look up videos in the background: first any missed earlier, then each one put in the `urls` queue."""
    db = connect()  # SQLite connections can't be shared between threads
    retry_at = {}
    for backlog in (watched_youtube_urls(db), iter(urls.get, None)):
        for url in backlog:
            vid = youtube_video_id(url)
            if time.time() < retry_at.get(vid, 0):
                continue
            try:
                ok = cache_youtube_video(db, url)
            except sqlite3.Error:
                db.rollback()
                ok = False
            if not ok:
                retry_at[vid] = time.time() + LOOKUP_RETRY_SECONDS
    db.close()


def youtube_summary(db, since, until, top):
    """Return (total secs, [(channel, secs)], [(video title, channel, secs)]) for a time range.

    The lists are cut to `top` rows. The total covers every video.
    """
    rows = db.execute(f"""SELECT url, title, {CLIPPED} FROM sessions WHERE {IN_RANGE}
        AND domain IN ('youtube.com', 'm.youtube.com', 'youtu.be') GROUP BY url""",
        {"since": since, "until": until}).fetchall()
    cache = {vid: (title, channel) for vid, title, channel in db.execute("SELECT * FROM youtube_videos")}
    videos, channels = {}, {}
    for url, page_title, secs in rows:
        vid = youtube_video_id(url)
        if not vid:
            continue
        title, channel = cache.get(vid, (None, None))
        title, channel = title or clean_youtube_title(page_title), channel or "(unknown channel)"
        prev = videos.get(vid, (title, channel, 0))
        videos[vid] = (title, channel, prev[2] + secs)
        channels[channel] = channels.get(channel, 0) + secs
    by_time = lambda item: -item[-1]
    return (sum(channels.values()),
            sorted(channels.items(), key=by_time)[:top],
            sorted(videos.values(), key=by_time)[:top])


def claim_tracker_lock():
    """Return an open file that marks this process as the tracker, or None if another one is running.

    Two trackers would each record the same minutes, and reports would count them twice.
    macOS releases the lock when the process ends, even after a crash.
    """
    f = open(LOCK_PATH, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def sleep_clock():
    """A number that only grows while the Mac is asleep (the uptime clock stops, the wall clock doesn't)."""
    return time.time() - time.clock_gettime(time.CLOCK_UPTIME_RAW)


def track(_args):
    db = connect()
    lock = claim_tracker_lock()  # keep the reference: closing the file releases the lock
    if not lock:
        sys.exit("Another tracker is already running, so this one would count your time twice.")
    lookups = queue.SimpleQueue()
    threading.Thread(target=youtube_worker, args=(lookups,), daemon=True).start()
    last_id, last_sample, last_key, last_ts = None, None, None, 0.0
    print(f"tracking → {DB_PATH}", flush=True)
    was_locked, last_sleep_clock = False, sleep_clock()
    while True:
        now = time.time()
        slept = sleep_clock() - last_sleep_clock
        last_sleep_clock += slept
        woke_from_sleep = slept > 5
        if screen_locked():
            was_locked, last_id = True, None
            time.sleep(POLL_SECONDS)
            continue
        if was_locked or woke_from_sleep:
            # Just unlocked/woke: give the browsers a moment before poking them again.
            was_locked, last_id = False, None
            time.sleep(UNLOCK_GRACE_SECONDS)
            continue
        s = sample(db, last_sample if last_id is not None else None)
        if s is None:
            last_id = None
        else:
            app, domain, url, title = s
            key = (app, domain, url)  # the full URL, so pages that only differ in the query stay separate
            contiguous = last_id is not None and now - last_ts <= GAP_SECONDS
            if contiguous and key == last_key:
                db.execute("UPDATE sessions SET end_ts = ?, title = COALESCE(?, title) WHERE id = ?",
                           (now, title, last_id))
            else:
                start = last_ts if contiguous else now
                cur = db.execute(
                    "INSERT INTO sessions (start_ts, end_ts, app, domain, url, title) VALUES (?, ?, ?, ?, ?, ?)",
                    (start, now, app, domain, clean_url(url), title))
                last_id = cur.lastrowid
                if youtube_video_id(url):
                    lookups.put(url)
            last_sample, last_key, last_ts = s, key, now
            db.commit()
        time.sleep(POLL_SECONDS)


def now_cmd(_args):
    print(f"idle for {idle_seconds():.0f}s")
    print(sample(connect()) or "(idle or paused — not recording)")


def fmt_duration(seconds):
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def print_table(title, rows, total, width=30, name_max=40):
    if not rows:
        return
    print(f"\n{title}")
    name_w = min(max(len(r[0]) for r in rows), name_max)
    longest = rows[0][1] or 1  # a site seen in a single poll has 0 seconds
    for name, secs in rows:
        bar = "█" * max(1, round(width * secs / longest))
        print(f"  {name[:name_w]:<{name_w}}  {fmt_duration(secs):>7}  {secs / total:4.0%}  {bar}")


CLIPPED = "SUM(MIN(end_ts, :until) - MAX(start_ts, :since))"
IN_RANGE = "end_ts > :since AND start_ts < :until"


def day_start(day):
    return dt.datetime.combine(day, dt.time()).timestamp()


def date_range(first_day, last_day):
    """(since, until) timestamps covering both days and the ones between them, but nothing after now."""
    return day_start(first_day), min(day_start(last_day + dt.timedelta(days=1)), time.time())


def time_range(days):
    """(since, until) timestamps covering the last `days` days, including today."""
    today = dt.date.today()
    return date_range(today - dt.timedelta(days=days - 1), today)


def summary(db, since, until, top):
    """Return (total_seconds, [(app, secs)], [(domain, secs)]) for a time range."""
    p = {"since": since, "until": until, "top": top}
    total = db.execute(f"SELECT {CLIPPED} FROM sessions WHERE {IN_RANGE}", p).fetchone()[0] or 0
    apps = db.execute(f"""SELECT app, {CLIPPED} AS t FROM sessions WHERE {IN_RANGE}
        GROUP BY app ORDER BY t DESC LIMIT :top""", p).fetchall()
    sites = db.execute(f"""SELECT domain, {CLIPPED} AS t FROM sessions
        WHERE {IN_RANGE} AND domain IS NOT NULL GROUP BY domain ORDER BY t DESC LIMIT :top""", p).fetchall()
    return total, apps, sites


def current_activity(db):
    """The site or app recorded in the last few seconds, or None if idle/paused."""
    row = db.execute("SELECT COALESCE(domain, app), end_ts FROM sessions ORDER BY end_ts DESC LIMIT 1").fetchone()
    return row[0] if row and time.time() - row[1] < GAP_SECONDS + POLL_SECONDS else None


# --- Focus -----------------------------------------------------------------
#
# Focus = productive / (productive + social + entertainment). Neutral time is left out.
# Categories are applied when reading, so editing categories.json also re-sorts past days.

CATEGORIES = ("productive", "social", "entertainment", "neutral")


def load_categories():
    """Read categories.json into {"apps" | "sites" | "youtube_channels": {lowercase name: category}}."""
    with open(CATEGORIES_PATH, encoding="utf-8") as f:
        config = json.load(f)
    lookup = {"apps": {}, "sites": {}, "youtube_channels": {}}
    for category in CATEGORIES:
        for kind, names in config.get(category, {}).items():
            for name in names:
                other = lookup[kind].setdefault(name.lower(), category)
                if other != category:
                    raise ValueError(f"{name!r} is listed under both {other} and {category}")
    return lookup


def site_category(domain, sites):
    """Category of the closest listed site: docs.google.com wins over google.com. None if unlisted."""
    while domain:
        if domain in sites:
            return sites[domain]
        domain = domain.partition(".")[2]
    return None


def categorize(app, domain, url, channels, lookup):
    """Return (display name, category). The category is None for anything not in categories.json."""
    if not domain:
        return app, lookup["apps"].get(app.lower())
    if domain not in YOUTUBE_DOMAINS:
        return domain, site_category(domain, lookup["sites"])
    default = site_category(domain, lookup["sites"])
    if urlparse(url or "").path.startswith("/shorts/"):
        return "YouTube Shorts", default  # whatever the channel
    vid = youtube_video_id(url)
    if not vid:
        return "YouTube (browsing)", default
    channel = channels.get(vid) or "(unknown channel)"
    return f"YouTube: {channel}", lookup["youtube_channels"].get(channel.lower(), default)


def focus_items(db, since, until, lookup):
    """Return [(name, category or None, secs)] for a time range, longest first."""
    channels = dict(db.execute("SELECT video_id, channel FROM youtube_videos"))
    rows = db.execute(f"""SELECT app, domain,
            CASE WHEN domain IN ('youtube.com', 'm.youtube.com', 'youtu.be') THEN url END, {CLIPPED}
        FROM sessions WHERE {IN_RANGE} GROUP BY 1, 2, 3""", {"since": since, "until": until})
    totals = {}
    for app, domain, url, secs in rows:
        key = categorize(app, domain, url, channels, lookup)
        totals[key] = totals.get(key, 0) + secs
    return sorted(((name, cat, secs) for (name, cat), secs in totals.items()), key=lambda item: -item[2])


def category_totals(items):
    totals = dict.fromkeys(CATEGORIES, 0)
    for _, category, secs in items:
        totals[category or "neutral"] += secs
    return totals


def category_rows(items, category):
    """Return [(label, secs)] for one category, marking anything not in categories.json as unsorted."""
    return [(name if cat else f"{name} (unsorted)", secs) for name, cat, secs in items
            if (cat or "neutral") == category]


def focus_score(totals):
    """Productive share of all non-neutral time (0 to 1), or None if there isn't any."""
    counted = totals["productive"] + totals["social"] + totals["entertainment"]
    return totals["productive"] / counted if counted else None


def fmt_focus(score):
    return "–" if score is None else f"{score:.0%}"


def session_log(db, since, until, lookup):
    """Return the focus sessions in a time range, oldest first.

    A session is about the work, not the app: moving between productive apps and sites keeps it going.
    Neutral time doesn't count either way. A session ends after GLANCE_SECONDS of distraction, or
    AWAY_SECONDS without anything productive. Every productive second is in exactly one session.

    Each session is a dict:
      start, end   timestamps of its first and last productive moment
      secs         productive seconds in it
      work         {name: secs} of what those seconds went on
      last         name of the last productive thing before it ended
      pulled_to    name of the distraction that ended it, or None if it ended any other way
      distracted   seconds of distraction between its end and the next session
    """
    channels = dict(db.execute("SELECT video_id, channel FROM youtube_videos"))
    rows = db.execute(f"""SELECT app, domain, url, MAX(start_ts, :since), MIN(end_ts, :until)
        FROM sessions WHERE {IN_RANGE} ORDER BY start_ts, id""", {"since": since, "until": until})
    log = []
    in_session, distracted, glances = False, 0, {}
    for app, domain, url, start, end in rows:
        secs = end - start
        if not secs:
            continue  # seen in a single poll
        if log and start - log[-1]["end"] > AWAY_SECONDS:
            in_session = False
        name, category = categorize(app, domain, url, channels, lookup)
        if category == "productive":
            if not in_session:
                log.append({"start": start, "secs": 0, "work": {}, "pulled_to": None})
                in_session, distracted = True, 0
            session = log[-1]
            session["secs"] += secs
            session["work"][name] = session["work"].get(name, 0) + secs
            session.update(end=end, last=name, distracted=0)
            # Work pays glances back second for second, so that flicking back and forth still adds up.
            distracted = max(0, distracted - secs)
            glances = {}
        elif category in ("social", "entertainment") and log:
            log[-1]["distracted"] += secs
            if in_session:
                # Only count up to the limit, so the blame goes to what used it up and not what came after.
                glances[name] = glances.get(name, 0) + min(secs, GLANCE_SECONDS - distracted)
                distracted += secs
                if distracted > GLANCE_SECONDS:
                    in_session = False
                    log[-1]["pulled_to"] = max(glances, key=glances.get)
    return log


def focus_sessions(db, since, until, lookup):
    """Return ([productive secs in each session], times pulled away) for a time range, oldest first."""
    log = session_log(db, since, until, lookup)
    return [session["secs"] for session in log], sum(session["pulled_to"] is not None for session in log)


def fmt_average(sessions):
    return fmt_duration(sum(sessions) / len(sessions)) if sessions else "–"


def daily_focus(db, since, until, lookup):
    """Return [(date, focus score or None, tracked secs, focus sessions)] for a time range, latest day first."""
    result = []
    while until > since:
        day = dt.date.fromtimestamp(until - 0.001)
        start = max(since, day_start(day))
        totals = category_totals(focus_items(db, start, until, lookup))
        sessions, _ = focus_sessions(db, start, until, lookup)
        result.append((day, focus_score(totals), sum(totals.values()), sessions))
        until = start
    return result


def hourly(db, since, until, lookup):
    """Return {hour of the day: (category totals, [sessions you were pulled away from in that hour])}."""
    hours = {}
    channels = dict(db.execute("SELECT video_id, channel FROM youtube_videos"))
    rows = db.execute(f"""SELECT app, domain, url, MAX(start_ts, :since), MIN(end_ts, :until)
        FROM sessions WHERE {IN_RANGE}""", {"since": since, "until": until})
    for app, domain, url, start, end in rows:
        category = categorize(app, domain, url, channels, lookup)[1] or "neutral"
        while start < end:
            now = dt.datetime.fromtimestamp(start)
            cut = min(end, start + 3600 - (now.minute * 60 + now.second + now.microsecond / 1e6))
            totals, _ = hours.setdefault(now.hour, (dict.fromkeys(CATEGORIES, 0), []))
            totals[category] += cut - start
            start = cut
    for session in session_log(db, since, until, lookup):
        if session["pulled_to"]:
            # It ended with a productive moment, so there's always an entry. A moment on the hour counts as before it.
            hours[dt.datetime.fromtimestamp(session["end"] - 0.001).hour][1].append(session)
    return dict(sorted(hours.items()))


# --- Reports -----------------------------------------------------------------

def print_columns(headers, rows):
    """Print a table of text. The first column is aligned left and the others right."""
    widths = [max(len(row[i]) for row in [headers, *rows]) for i in range(len(headers))]
    for row in [headers, *rows]:
        cells = [f"{cell:>{width}}" for cell, width in zip(row[1:], widths[1:])]
        print("  ".join([f"  {row[0]:<{widths[0]}}", *cells]))


def session_day(session):
    return dt.date.fromtimestamp(session["end"] - 0.001)


def worst_day(sessions):
    """The day with the most of these sessions, e.g. "19× on Sun 27 Dec". It tells a habit from one bad day."""
    days = [session_day(session) for session in sessions]
    if not days:
        return "–"
    worst = max(sorted(set(days)), key=days.count)
    return f"{days.count(worst)}× on {worst:%a %d %b}"


def per_hour(count, productive):
    """How often something happened per productive hour. Under 15 minutes of work is too little to say."""
    return f"{count / (productive / 3600):.1f}" if productive >= 900 else "–"


def focus_report(db, label, since, until, top):
    lookup = load_categories()
    items = focus_items(db, since, until, lookup)
    totals = category_totals(items)
    total = sum(totals.values())
    print(f"{label} — Focus {fmt_focus(focus_score(totals))}")
    sessions, pulled_away = focus_sessions(db, since, until, lookup)
    print(f"Sessions — average {fmt_average(sessions)}, longest {fmt_duration(max(sessions, default=0))}, "
          f"pulled away {pulled_away}× ({per_hour(pulled_away, totals['productive'])} per productive hour)")
    days = daily_focus(db, since, until, lookup)
    if len(days) > 1:
        print("\nDaily")
        for day, score, secs, day_sessions in days:
            if secs:
                bar = "█" * round(30 * (score or 0))
                print(f"  {day:%a %d %b}  {fmt_focus(score):>4}  {fmt_duration(secs):>7}  "
                      f"avg {fmt_average(day_sessions):>3}  {bar}")
    for category in CATEGORIES:
        print_table(f"{category.capitalize()} — {fmt_duration(totals[category])}",
                    category_rows(items, category)[:top], total)


def pull_rows(pulls, name_of, top):
    """Table rows for what pulled you away, most often first."""
    groups = {}
    for session in pulls:
        groups.setdefault(name_of(session), []).append(session)
    return [(name, f"{len(group)}×", f"{len(group) / len(pulls):.0%}", str(len({session_day(s) for s in group})),
             worst_day(group), fmt_secs(statistics.median(s["distracted"] for s in group)))
            for name, group in sorted(groups.items(), key=lambda item: -len(item[1]))[:top]]


def fmt_secs(seconds):
    return f"{int(seconds)}s" if seconds < 60 else fmt_duration(seconds)


def sessions_report(db, label, since, until, top):
    log = session_log(db, since, until, load_categories())
    pulls = [session for session in log if session["pulled_to"]]
    secs = [session["secs"] for session in log]
    print(f"{label} — {len(log)} focus sessions, average {fmt_average(secs)}, "
          f"longest {fmt_duration(max(secs, default=0))}")
    print(f"Pulled away {len(pulls)}× ({per_hour(len(pulls), sum(secs))} per productive hour)")
    if pulls:
        headers = ("", "times", "share", "days", "worst day", "typically gone")
        print("\nWhat pulled you away")
        print_columns(headers, pull_rows(pulls, lambda s: s["pulled_to"], top))
        print("\nWhat you were doing just before")
        print_columns(headers, pull_rows(pulls, lambda s: f"{s['last']} → {s['pulled_to']}", top))
        print("\nHow long you'd been working")
        rows, low = [], 0
        for name, high in (("under 1m", 60), ("1m to 5m", 300), ("5m to 15m", 900), ("15m to 30m", 1800),
                           ("30m or more", float("inf"))):
            count = sum(low <= s["secs"] < high for s in pulls)
            rows.append((name, f"{count}×", f"{count / len(pulls):.0%}"))
            low = high
        print_columns(("", "times", "share"), rows)
    longer = [session for session in reversed(log) if session["secs"] >= 60]
    if longer:
        print(f"\nSessions of a minute or more, newest first ({min(top, len(longer))} of {len(longer)})")
        for s in longer[:top]:
            start, end = (dt.datetime.fromtimestamp(s[key]) for key in ("start", "end"))
            work = ", ".join(sorted(s["work"], key=s["work"].get, reverse=True)[:3])
            if s["pulled_to"]:
                ending = f"pulled away to {s['pulled_to']} from {s['last']}, gone {fmt_secs(s['distracted'])}"
            else:
                ending = "still going" if time.time() - s["end"] < AWAY_SECONDS else "time away"
            print(f"  {start:%a %d %b %H:%M}–{end:%H:%M}  {fmt_duration(s['secs']):>7}  {work}  [{ending}]")


def hours_report(db, label, since, until):
    hours = hourly(db, since, until, load_categories())
    print(f"{label} by hour of the day\n")
    rows = []
    for hour, (totals, pulls) in hours.items():
        rows.append((f"{hour:02}:00", fmt_duration(sum(totals.values())), fmt_duration(totals["productive"]),
                     fmt_focus(focus_score(totals)), f"{len(pulls)}×", per_hour(len(pulls), totals["productive"]),
                     worst_day(pulls)))
    print_columns(("", "tracked", "productive", "focus", "pulled away", "per productive hour", "worst day"), rows)


def report(args):
    db = connect()
    today = dt.date.today()
    if args.first or args.last:
        last = min(args.last or today, today)
        first = args.first or last
        since, until = date_range(first, last)
        label = f"{first:%a %d %b %Y}" if first == last else f"{first:%d %b %Y} – {last:%d %b %Y}"
    else:
        days = args.days or 1
        since, until = time_range(days)
        label = "Today" if days == 1 else f"Last {days} days"
    total, apps, sites = summary(db, since, until, args.top)
    if not total:
        print(f"{label}: nothing tracked.")
        return

    if args.focus:
        focus_report(db, label, since, until, args.top)
        return

    if args.sessions:
        sessions_report(db, label, since, until, args.top)
        return

    if args.hours:
        hours_report(db, label, since, until)
        return

    if args.youtube:
        backfill_youtube(db)
        youtube_total, channels, videos = youtube_summary(db, since, until, args.top)
        print(f"{label} on YouTube — {fmt_duration(youtube_total)}")
        print_table("Channels", channels, total)
        print_table("Videos", [(f"{c} · {t}", secs) for t, c, secs in videos], total, name_max=60)
        return

    if args.site:
        p = {"since": since, "until": until, "site": args.site}
        rows = db.execute(f"""SELECT COALESCE(title, url), {CLIPPED} AS t FROM sessions
            WHERE {IN_RANGE} AND domain = :site GROUP BY 1 ORDER BY t DESC""", p).fetchall()
        site_total = sum(r[1] for r in rows)
        print(f"{label} on {args.site} — {fmt_duration(site_total)}")
        print_table("Pages", [(name or "(no title)", secs) for name, secs in rows[:args.top]], site_total or 1)
        return

    print(f"{label} — {fmt_duration(total)} active")
    print_table("Apps", apps, total)
    print_table("Websites", sites, total)


def date(text):
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a date like 2026-12-31")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("track").set_defaults(func=track)
    sub.add_parser("now").set_defaults(func=now_cmd)
    r = sub.add_parser("report")
    r.add_argument("--days", type=int, help="how many days back, including today (default 1)")
    r.add_argument("--from", dest="first", type=date, metavar="DATE", help="first day, e.g. 2026-12-25")
    r.add_argument("--to", dest="last", type=date, metavar="DATE",
                   help="last day, included (default today). On its own, just that day")
    r.add_argument("--top", type=int, default=15, help="rows per table (default 15)")
    r.add_argument("--site", help="break down one website by page, e.g. github.com")
    r.add_argument("--youtube", action="store_true", help="break down YouTube by channel and video")
    r.add_argument("--focus", action="store_true", help="show productive vs distracting time")
    r.add_argument("--sessions", action="store_true", help="show focus sessions and what pulled you away from them")
    r.add_argument("--hours", action="store_true", help="show focus and being pulled away by hour of the day")
    r.set_defaults(func=report)
    args = parser.parse_args()
    if args.cmd == "report" and args.first and args.last and args.first > args.last:
        r.error("--from is after --to")
    if args.cmd == "report" and args.days and (args.first or args.last):
        r.error("use either --days, or --from and --to")
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
