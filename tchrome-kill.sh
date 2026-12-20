#!/usr/bin/env bash
set -euo pipefail

# Kill tchrome app processes
pkill -f '(^|/)(python[0-9.]* )?.*tchrome\.py(\s|$)' || true

# Kill Chrome processes using a tchrome profile dir
pkill -f -- '--user-data-dir=.*\.tchrome(\s|$)' || true

# Kill detached reaper/watcher processes (they reference browser-session.json)
pkill -f 'browser-session\.json' || true

# Remove stale session files
rm -f "$HOME/.tchrome/browser-session.json" ./.tchrome/browser-session.json 2>/dev/null || true

sleep 0.2
echo "tchrome processes killed"
