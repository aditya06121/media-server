#!/usr/bin/env bash
#
# Removes the service and, if asked, the state it keeps.
# It NEVER touches your media: ~/media/series and ~/media/library are left
# exactly as they are.

set -euo pipefail

RUN_USER="${SUDO_USER:-$USER}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
UNIT_PATH="/etc/systemd/system/stream-server.service"
STATE_DIR="$RUN_HOME/.local/share/stream-server"
CACHE_DIR="$RUN_HOME/.cache/stream-server"

say()  { printf '\n\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }

PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

say "Stopping and disabling the service"
sudo systemctl stop stream-server.service 2>/dev/null || true
sudo systemctl disable stream-server.service 2>/dev/null || true
sudo rm -f "$UNIT_PATH"
sudo systemctl daemon-reload
sudo systemctl reset-failed stream-server.service 2>/dev/null || true
echo "    service removed"

if [ "$PURGE" -eq 1 ]; then
    say "Removing state and cache"
    echo "    $STATE_DIR  (watch history, library index, overrides)"
    echo "    $CACHE_DIR  (posters, extracted subtitles)"
    rm -rf "$STATE_DIR" "$CACHE_DIR"
    if [ -d "$RUN_HOME/media/library/.variants" ]; then
        echo "    $RUN_HOME/media/library/.variants  (audio-delayed copies)"
        rm -rf "$RUN_HOME/media/library/.variants"
    fi
    echo "    done"
else
    say "State kept"
    echo "    Watch history and the library index are still in $STATE_DIR"
    echo "    Re-run with --purge to remove them as well."
fi

say "Your media was not touched"
echo "    $RUN_HOME/media/series   (downloads)"
echo "    $RUN_HOME/media/library  (processed files)"
echo
echo "    Delete the checkout yourself when you are done with it."
echo "    ffmpeg and subliminal were left installed; remove them with:"
echo "        sudo apt-get autoremove --purge ffmpeg subliminal"
