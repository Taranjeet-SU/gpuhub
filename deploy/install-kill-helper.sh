#!/bin/bash
# Installs the GPU Hub stop helper so the portal can stop OTHER users' GPU processes.
# Run once:  sudo bash ~/gpuhub/deploy/install-kill-helper.sh
# Remove:    sudo rm /usr/local/sbin/gpuhub-kill /etc/sudoers.d/gpuhub-kill
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }

PORTAL_USER="${PORTAL_USER:-${SUDO_USER:?run via sudo, or set PORTAL_USER}}"
SRC="$(cd "$(dirname "$0")" && pwd)/gpuhub-kill"

# root-owned copy, so the portal user cannot modify what sudo runs
install -o root -g root -m 0755 "$SRC" /usr/local/sbin/gpuhub-kill

# allow ONLY this one command, without a password, for the portal user
TMP=$(mktemp)
echo "$PORTAL_USER ALL=(root) NOPASSWD: /usr/local/sbin/gpuhub-kill" > "$TMP"
visudo -cf "$TMP" >/dev/null
install -o root -g root -m 0440 "$TMP" /etc/sudoers.d/gpuhub-kill
rm -f "$TMP"

echo "Installed /usr/local/sbin/gpuhub-kill; $PORTAL_USER may run it via sudo without a password."
