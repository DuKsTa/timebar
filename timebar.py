#!/usr/bin/env python3
"""TimeBar — menu bar widget showing what timing.py has recorded."""
import os
import subprocess
from contextlib import closing

import objc
import rumps
from AppKit import (NSApplication, NSAttributedString, NSColor, NSFont,
                    NSFontAttributeName, NSForegroundColorAttributeName)
from Foundation import NSObject

import timing
from dashboard import server as dashboard

REFRESH_SECONDS = 1
TOP_SITES = 8
TOP_APPS = 5
TOP_IN_CATEGORY = 12
NAME_WIDTH = 22
BAR_WIDTH = 12


def styled(text, mono=True, secondary=False, bold=False):
    """A menu item whose text uses our own font/colour (so info rows aren't greyed out)."""
    item = rumps.MenuItem(text)
    if mono:
        font = NSFont.monospacedSystemFontOfSize_weight_(12, 0.3 if bold else 0)
    else:
        font = NSFont.boldSystemFontOfSize_(13) if bold else NSFont.menuFontOfSize_(13)
    color = NSColor.secondaryLabelColor() if secondary else NSColor.labelColor()
    attrs = {NSFontAttributeName: font, NSForegroundColorAttributeName: color}
    item._menuitem.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(text, attrs))
    return item


def bar_rows(rows, empty_text, width=NAME_WIDTH):
    if not rows:
        return [styled(f"  {empty_text}", secondary=True)]
    top = rows[0][1] or 1
    items = []
    for name, secs in rows:
        name = name if len(name) <= width else name[:width - 1] + "…"
        bar = "▇" * max(1, round(BAR_WIDTH * secs / top))
        items.append(styled(f"{name:<{width}} {timing.fmt_duration(secs):>7}  {bar}"))
    return items


def load_categories():
    """The category lookup, or None if categories.json is missing or has a mistake in it."""
    try:
        return timing.load_categories()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def category_breakdown(rows):
    """Submenu shown when hovering over a category: what the time went on."""
    top = [row for row in rows[:TOP_IN_CATEGORY] if row[1] >= 60]
    rest = rows[len(top):]  # rows are sorted, so this is everything not shown
    items = bar_rows(top, "nothing over a minute yet", width=36)
    if top and rest:
        name = f"{len(rest)} more"
        items.append(styled(f"{name:<36} {timing.fmt_duration(sum(secs for _, secs in rest)):>7}", secondary=True))
    return items


def focus_section(db, days, lookup):
    """Return (focus label, menu items) with time per category, sessions and, for a week, focus per day."""
    if lookup is None:
        return "⚠", [styled("FOCUS", secondary=True, bold=True),
                     styled("  categories.json has an error", secondary=True), None]
    tracked = timing.focus_items(db, *timing.time_range(days), lookup)
    totals = timing.category_totals(tracked)
    label = timing.fmt_focus(timing.focus_score(totals))
    longest = max(totals.values()) or 1
    items = [styled(f"FOCUS {label}", secondary=True, bold=True)]
    for category, secs in totals.items():
        bar = "▇" * round(BAR_WIDTH * secs / longest)
        row = styled(f"{category.capitalize():<{NAME_WIDTH}} {timing.fmt_duration(secs):>7}  {bar}")
        row.update(category_breakdown(timing.category_rows(tracked, category)))
        items.append(row)
    sessions, pulled_away = timing.focus_sessions(db, *timing.time_range(days), lookup)
    items += [None, styled("FOCUS SESSIONS", secondary=True, bold=True)]
    for name, value in (("Average", timing.fmt_average(sessions)),
                        ("Longest", timing.fmt_duration(max(sessions, default=0))),
                        ("Pulled away", f"{pulled_away}×")):
        items.append(styled(f"{name:<{NAME_WIDTH}} {value:>7}"))
    items.append(None)
    if days == 7:
        items.append(styled("FOCUS BY DAY", secondary=True, bold=True))
        for day, score, secs, day_sessions in timing.daily_focus(db, *timing.time_range(days), lookup):
            bar = "▇" * round(BAR_WIDTH * (score or 0))
            name = f"{day:%a %d %b}"
            items.append(styled(f"{name:<{NAME_WIDTH - 5}} {timing.fmt_focus(score):>4} "
                                f"{timing.fmt_duration(secs):>7}  avg {timing.fmt_average(day_sessions):>3}  {bar}"))
        items.append(None)
    return label, items


def youtube_section(db, days):
    total, channels, videos = timing.youtube_summary(db, *timing.time_range(days), TOP_SITES)
    return total, [
        styled("CHANNELS", secondary=True, bold=True), *bar_rows(channels, "no channels yet"),
        None,
        styled("VIDEOS", secondary=True, bold=True),
        *bar_rows([(f"{title} · {channel}", secs) for title, channel, secs in videos], "no videos yet", width=48),
    ]


def period_section(db, days, lookup):
    focus, focus_items = focus_section(db, days, lookup)
    total, apps, sites = timing.summary(db, *timing.time_range(days), max(TOP_SITES, TOP_APPS))
    return f"{timing.fmt_duration(total)} · Focus {focus}", [
        *focus_items,
        styled("WEBSITES", secondary=True, bold=True), *bar_rows(sites[:TOP_SITES], "no websites yet"),
        None,
        styled("APPS", secondary=True, bold=True), *bar_rows(apps[:TOP_APPS], "no apps yet"),
    ]


class MenuOpenObserver(NSObject):
    """Rebuilds the dropdown right before it opens, instead of on every tick."""

    def initWithCallback_(self, callback):
        self = objc.super(MenuOpenObserver, self).init()
        self.callback = callback
        return self

    def menuNeedsUpdate_(self, _menu):
        self.callback()


class TimeBar(rumps.App):
    def __init__(self):
        super().__init__("TimeBar", title="⏱ –", quit_button=None)
        self.observer = MenuOpenObserver.alloc().initWithCallback_(self.rebuild_menu)  # NSMenu holds it weakly
        self.menu._menu.setDelegate_(self.observer)
        self.timer = rumps.Timer(self.update_title, REFRESH_SECONDS)
        self.timer.start()
        self.rebuild_menu()

    @property
    def paused(self):
        return os.path.exists(timing.PAUSE_FLAG)

    def toggle_pause(self, _):
        if self.paused:
            os.remove(timing.PAUSE_FLAG)
        else:
            open(timing.PAUSE_FLAG, "w").close()
        self.update_title()

    def update_title(self, _=None):
        """Cheap per-second update: just today's total and focus in the menu bar."""
        lookup = load_categories()
        with closing(timing.connect()) as db:
            today_total = timing.summary(db, *timing.time_range(1), 0)[0]
            items = timing.focus_items(db, *timing.time_range(1), lookup) if lookup else []
        focus = timing.fmt_focus(timing.focus_score(timing.category_totals(items))) if lookup else "⚠"
        self.title = f"{'⏸' if self.paused else '⏱'} {timing.fmt_duration(today_total)} · {focus}"

    def open_dashboard(self, _):
        subprocess.run(["open", dashboard.start()])

    def edit_categories(self, _):
        subprocess.run(["open", "-t", timing.CATEGORIES_PATH])

    def rebuild_menu(self):
        lookup = load_categories()
        with closing(timing.connect()) as db:
            today_label, today_items = period_section(db, 1, lookup)
            week_label, week_items = period_section(db, 7, lookup)
            month_label, month_items = period_section(db, 30, lookup)
            youtube_total, youtube_items = youtube_section(db, 1)
            current = timing.current_activity(db)

        if self.paused:
            status = "⏸  Tracking paused"
        elif current:
            status = f"●  Now: {current}"
        else:
            status = "☾  Idle"

        week = rumps.MenuItem(f"Last 7 Days — {week_label}")
        week.update(week_items)
        month = rumps.MenuItem(f"Last 30 Days — {month_label}")
        month.update(month_items)
        youtube = rumps.MenuItem(f"YouTube Today — {timing.fmt_duration(youtube_total)}")
        youtube.update(youtube_items)

        self.menu.clear()
        self.menu.update([
            styled(status, mono=False, secondary=True),
            styled(f"Today — {today_label}", mono=False, bold=True),
            *today_items,
            None,
            youtube,
            week,
            month,
            None,
            rumps.MenuItem("Open Dashboard", callback=self.open_dashboard),
            rumps.MenuItem("Edit Categories…", callback=self.edit_categories),
            rumps.MenuItem("Resume Tracking" if self.paused else "Pause Tracking", callback=self.toggle_pause),
            rumps.MenuItem("Quit TimeBar", callback=rumps.quit_application),
        ])


if __name__ == "__main__":
    app = TimeBar()
    NSApplication.sharedApplication().setActivationPolicy_(1)  # accessory: no Dock icon
    app.run()
