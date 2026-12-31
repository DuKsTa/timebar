#!/bin/zsh
# Installs TimeBar and starts it, now and every time you log in.
#
#   ./install.sh               install, update or restart
#   ./install.sh --uninstall   remove it, but keep your recorded data
#
# Everything it needs is copied to ~/Library/Application Support/timingapp,
# so you can move or delete this folder afterwards.
set -euo pipefail

SOURCE=${0:A:h}
SUPPORT="$HOME/Library/Application Support/timingapp"
APP="$SUPPORT/app"
PYTHON="$APP/.venv/bin/python"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/timingapp"
TRACKER=com.timebar.tracker
MENUBAR=com.timebar.app

fail() { echo "✗ $1" >&2; exit 1; }

stop_service() {
  launchctl bootout "gui/$UID/$1" 2>/dev/null || return 0
  # bootout returns before the service is gone, and starting it too early fails.
  for _ in {1..50}; do
    launchctl print "gui/$UID/$1" &>/dev/null || return 0
    sleep 0.1
  done
}

# start_service <label> <script> [args...]
start_service() {
  local label=$1 args="" arg
  shift
  for arg in "$PYTHON" "$@"; do args+="<string>$arg</string>"; done
  cat > "$AGENTS/$label.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>$args</array>
  <key>WorkingDirectory</key><string>$APP</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$LOGS/$label.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$label.log</string>
</dict></plist>
EOF
  launchctl bootstrap "gui/$UID" "$AGENTS/$label.plist"
}

[[ $(uname) == Darwin ]] || fail "TimeBar only works on macOS."
[[ $EUID -ne 0 ]] || fail "Run this as yourself, without sudo."
# Everything below is written to or deleted from folders inside $HOME, so make sure it's a real one.
[[ $HOME == /* && ${HOME:A} != / && -d $HOME ]] || fail "HOME isn't set to your home folder: '$HOME'"

case "${1:-}" in
  "") ;;
  --uninstall)
    stop_service $MENUBAR
    stop_service $TRACKER
    # ${X:?} stops the script if X is empty, so that rm can never be given a shorter path than intended.
    rm -f "${AGENTS:?}/${MENUBAR:?}.plist" "${AGENTS:?}/${TRACKER:?}.plist"
    rm -rf "${APP:?}"
    echo "✓ TimeBar is uninstalled. Your data is still in $SUPPORT"
    exit 0 ;;
  *) fail "Unknown option: $1. Use ./install.sh or ./install.sh --uninstall" ;;
esac

mkdir -p "$APP" "$AGENTS" "$LOGS"

# Set up Python first, so that if this fails a running TimeBar isn't touched.
if ! "$PYTHON" -c "import rumps" &>/dev/null; then
  python3 -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>/dev/null ||
    fail "TimeBar needs Python 3.9 or newer. Get it from https://python.org or run: brew install python"
  echo "Setting up Python (first time only)…"
  python3 -m venv --clear "$APP/.venv"
  rm -f "${APP:?}/requirements.txt"
fi
# $APP/requirements.txt is a copy of what was installed last. If nothing changed, skip this,
# so that restarting TimeBar is quick and works offline.
if ! cmp -s "$SOURCE/requirements.txt" "$APP/requirements.txt"; then
  echo "Installing Python packages…"
  # The pip that comes with older Pythons would spend minutes compiling, so update it first.
  "$PYTHON" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$PYTHON" -m pip install --quiet --disable-pip-version-check --require-hashes \
    --only-binary pyobjc-core,pyobjc-framework-Cocoa -r "$SOURCE/requirements.txt"
  cp "$SOURCE/requirements.txt" "$APP/"
fi

cp "$SOURCE/timing.py" "$SOURCE/timebar.py" "$APP/"
rm -rf "${APP:?}/dashboard"
cp -R "$SOURCE/dashboard" "$APP/"
if [[ ! -e "$SUPPORT/categories.json" ]]; then
  if [[ -e "$SOURCE/categories.json" ]]; then
    mv "$SOURCE/categories.json" "$SUPPORT/"  # older versions kept it in this folder
  else
    cp "$SOURCE/categories.default.json" "$SUPPORT/categories.json"
  fi
fi

stop_service $MENUBAR
stop_service $TRACKER
start_service $TRACKER "$APP/timing.py" track
start_service $MENUBAR "$APP/timebar.py"

sleep 3
for label in $TRACKER $MENUBAR; do
  launchctl print "gui/$UID/$label" 2>/dev/null | grep -q "state = running" ||
    fail "$label didn't start. See $LOGS/$label.log"
done
echo "✓ TimeBar is running. Look for ⏱ in your menu bar."
echo "  If macOS asks whether Python can control your browser, click Allow."
