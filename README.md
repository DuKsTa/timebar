# TimeBar - MacOS time tracking app

A small macOS menu bar app that shows where your computer time goes, and how much of it was productive.

It keeps track of the app you're using. In a browser, it also notes which website you're on. Then it gives you a **Focus** score for the day:

```
⏱ 5h 20m · 64%
```

Click it to see your top websites and apps, your YouTube channels, and the last 7 and 30 days. Hover over a category to see what's in it.

```
Today — 5h 20m · Focus 64%
Productive       2h 50m  ▇▇▇▇▇▇▇▇▇▇▇▇
Social           1h 05m  ▇▇▇▇▇
Entertainment       30m  ▇▇
Neutral             55m  ▇▇▇▇
```

## Install

You need a Mac with Python 3.9 or newer.

```sh
git clone https://github.com/DuKsTa/timebar.git
cd timebar
./install.sh
```

Look for ⏱ in your menu bar. TimeBar starts by itself when you log in.

The first time you use a browser, macOS asks whether Python can control it. Click **Allow**, or TimeBar can't tell which website you're on.

You can move or delete the folder once it's installed.

## How Focus works

Everything you do goes into one of four categories: productive, social, entertainment or neutral.

```
Focus = productive / (productive + social + entertainment)
```

Neutral time doesn't affect the score. Anything TimeBar doesn't recognise starts out as neutral.

To change what goes where, choose **Edit Categories…** in the menu. Your changes apply to past days too.

YouTube counts as social unless you put a channel in another category. Shorts always count as social.

### Focus sessions

Focus tells you how much of your time was productive. Sessions tell you whether that time came in long stretches or in bits. You don't start or stop them, TimeBar works them out:

- **Switching between productive things keeps a session going.** Terminal, editor and docs are one session, and so are your notes and a video from a channel you've marked productive.
- **More than 30 seconds of social or entertainment ends it.** Shorter glances are fine, but they add up if you keep flicking back and forth.
- **5 minutes without anything productive ends it too**, such as a break.

```
FOCUS SESSIONS
Average                    12m
Longest                    48m
Pulled away                 9×
```

**Average** is your productive time divided by the number of sessions, so it drops when you keep getting distracted. **Pulled away** is how often social or entertainment ended a session.

## Everyday use

| I want to… | Do this |
|---|---|
| Stop recording for a while | Choose **Pause Tracking** in the menu |
| Get the icon back after quitting | Run `./install.sh` again |
| Update to the latest version | `git pull`, then `./install.sh` |
| Remove TimeBar | `./install.sh --uninstall` (keeps your data) |

**Quit TimeBar** only closes the menu bar icon. Your time is still recorded in the background.

You can also get reports in the terminal:

```sh
./timing.py report                     # today
./timing.py report --focus --days 7    # Focus for each day this week
./timing.py report --youtube           # YouTube channels and videos
./timing.py report --site github.com   # pages on one site
```

## Privacy

Your history stays on your Mac, in a SQLite database at `~/Library/Application Support/timingapp/timing.db`. There's no account and nothing is uploaded.

- To find out a video's channel, TimeBar sends that video's ID to YouTube.
- Private windows in Chrome, Brave and Edge are recorded as "(private)", without the website. **Safari's private windows can't be detected, so those websites are recorded.** Pause tracking first if that matters to you.

## Good to know

- Websites are tracked in Chrome, Safari, Brave and Edge. Other browsers only show up as apps.
- Time stops counting after 2 minutes without the keyboard or mouse, unless a video or audio is playing.

## If something isn't working

- **No websites showing up:** open **System Settings → Privacy & Security → Automation** and allow Python to control your browser.
- **⚠ instead of a score:** there's a mistake in your categories file, often a missing comma or the same name in two categories.
- **No ⏱ in the menu bar:** run `./install.sh` again. If it still doesn't start, look in `~/Library/Logs/timingapp`.
