#!/bin/bash
# macOS: run the farmer 24/7 as a LaunchAgent. It starts at login, restarts if it ever
# exits, and holds a `caffeinate` assertion so the Mac doesn't idle-sleep while it runs
# (on battery, macOS may still sleep when the lid closes).
# macOS blocks background services from reading Documents/Desktop/Downloads, so the service
# runs from a copy in ~/Library/Application Support/kickfarm-service. Re-run this after code changes
# to update that copy; your data (sign-in, settings, history) there is kept.
#   ./install_service.sh            install + start
#   ./install_service.sh uninstall  stop + remove
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL=com.local.kickfarm
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
if [ "${1:-}" = "uninstall" ]; then
  launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"; echo "Removed."; exit 0
fi
SRC="$(pwd)"
DIR="$HOME/Library/Application Support/kickfarm-service"
mkdir -p "$DIR" "$HOME/Library/LaunchAgents"
rsync -a --delete --exclude .venv --exclude data --exclude tests "$SRC/" "$DIR/"
# first install: carry over sign-in, settings and history (not the browser profile)
if [ ! -d "$DIR/data" ] && [ -d "$SRC/data" ]; then
  rsync -a --exclude browser-profile --exclude '*.log' "$SRC/data/" "$DIR/data/"
fi
mkdir -p "$DIR/data"
cd "$DIR"
[ -x .venv/bin/python ] || ./setup.sh
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-is</string>
    <string>$DIR/.venv/bin/python</string><string>-m</string><string>kickfarm</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DIR/data/service.out.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/service.err.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed in $DIR"
echo "Dashboard: http://127.0.0.1:8787/   Log: $DIR/data/kickfarm.log"
