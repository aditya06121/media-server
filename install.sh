#!/usr/bin/env bash
#
# Installer for stream-server.  Run it on the Pi, from the cloned repo:
#
#     cd ~/stream-server && ./install.sh
#
# It installs apt packages, creates the media and state directories, writes
# config.ini if it is missing, and installs + starts the systemd unit.
# It is safe to re-run: nothing is overwritten except the unit file.

set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
UNIT_PATH="/etc/systemd/system/stream-server.service"
PORT="8000"

say()  { printf '\n\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] && die "Run this as your normal user, not as root. It will ask for sudo where it needs to."

say "Installing into $INSTALL_DIR for user $RUN_USER"

# ---------------------------------------------------------------- packages
say "Installing apt packages"
sudo apt-get update
# util-linux provides ionice; coreutils provides nice.  Both are normally
# present already, but naming them makes the dependency explicit.
sudo apt-get install -y --no-install-recommends \
    python3 ffmpeg util-linux coreutils

# subliminal was removed from Debian testing in 2025 over a dependency
# problem, so on trixie `apt install subliminal` may well fail.  Try apt, then
# a private venv, then give up gracefully - the feature self-disables and
# embedded tracks and .srt files beside the video keep working.
say "Looking for subliminal (optional)"
STATE_DIR="$RUN_HOME/.local/share/stream-server"
if sudo apt-get install -y --no-install-recommends subliminal 2>/dev/null; then
    echo "    installed from apt"
elif sudo apt-get install -y --no-install-recommends python3-subliminal 2>/dev/null; then
    echo "    python3-subliminal installed from apt"
else
    warn "subliminal is not in apt on this release; trying a private venv"
    if sudo apt-get install -y --no-install-recommends python3-venv >/dev/null 2>&1 \
       && python3 -m venv "$STATE_DIR/venv" >/dev/null 2>&1 \
       && "$STATE_DIR/venv/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 \
       && "$STATE_DIR/venv/bin/pip" install --quiet subliminal >/dev/null 2>&1; then
        echo "    installed into $STATE_DIR/venv"
    else
        rm -rf "$STATE_DIR/venv"
        warn "subliminal could not be installed. Automatic subtitle download will be"
        warn "disabled. Embedded subtitle tracks and .srt files next to a video still work."
    fi
fi

say "Tool versions"
python3 --version
ffmpeg -version | head -1
ffprobe -version | head -1
if command -v qbittorrent-nox >/dev/null 2>&1; then
    qbittorrent-nox --version || true
fi

# ------------------------------------------------------------- directories
say "Creating directories"
for d in "$RUN_HOME/media/series" \
         "$RUN_HOME/media/library" \
         "$STATE_DIR" \
         "$RUN_HOME/.cache/stream-server"; do
    mkdir -p "$d"
    echo "    $d"
done

# ------------------------------------------------------------------ config
if [ -f "$INSTALL_DIR/config.ini" ]; then
    say "config.ini already exists, leaving it alone"
else
    say "Writing config.ini from the example"
    cp "$INSTALL_DIR/config.example.ini" "$INSTALL_DIR/config.ini"
    chmod 600 "$INSTALL_DIR/config.ini"
    # The example already holds the current defaults, so a brand new install
    # has nothing to migrate.  Recording them as done stops the first service
    # start from "migrating" settings it was only just given.
    ( cd "$INSTALL_DIR" && python3 -m stream_server.migrate \
        "$INSTALL_DIR/config.ini" --mark-applied ) || true
    warn "dry_run is ON. Nothing will be deleted until you turn it off."
fi

if [ ! -f "$RUN_HOME/.qbt-pass" ]; then
    warn "No $RUN_HOME/.qbt-pass found. Create it with your qBittorrent WebUI password:"
    warn "    printf '%s' 'your-password' > ~/.qbt-pass && chmod 600 ~/.qbt-pass"
else
    chmod 600 "$RUN_HOME/.qbt-pass"
fi

PORT="$(sed -n 's/^port *= *\([0-9]\+\).*/\1/p' "$INSTALL_DIR/config.ini" | head -1)"
PORT="${PORT:-8000}"

# ------------------------------------------------------------- sanity check
say "Checking the server starts and can read its config"
( cd "$INSTALL_DIR" && python3 -m stream_server --config "$INSTALL_DIR/config.ini" --scan-only ) \
    || die "The server failed to start. Fix the errors above before continuing."

# ----------------------------------------------------------------- systemd
say "Installing the systemd unit"
sed -e "s|__USER__|$RUN_USER|g" \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    "$INSTALL_DIR/systemd/stream-server.service" | sudo tee "$UNIT_PATH" >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable stream-server.service
sudo systemctl restart stream-server.service

sleep 3
if systemctl is-active --quiet stream-server.service; then
    IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    say "Running."
    echo
    echo "    On this machine : http://localhost:$PORT"
    [ -n "${IP:-}" ] && echo "    On your network : http://$IP:$PORT"
    [ -n "${IP:-}" ] && echo "    Device check    : http://$IP:$PORT/selftest"
    echo
    echo "    Logs    : journalctl -u stream-server -f"
    echo "    Restart : sudo systemctl restart stream-server"
    echo
    warn "Converted files are written into your download folder and the originals"
    warn "are DELETED once the conversion has been verified, so each episode ends up"
    warn "as one file. To watch what it would do before it does it, set dry_run = true"
    warn "in config.ini and read 'DRY RUN: would delete' in the log."
else
    die "The service did not start. Run: journalctl -u stream-server -n 50 --no-pager"
fi
