#!/usr/bin/env bash
set -Eeuo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEB="$DIR/j-os-desktop_2.0.7_all.deb"
if [[ ! -f "$DEB" ]]; then
    DEB="$(ls /run/media/*/JOS_DEBS/j-os-desktop_2.0.7_all.deb 2>/dev/null | head -n 1 || true)"
fi
if [[ -z "$DEB" || ! -f "$DEB" ]]; then
    echo "ERROR: j-os-desktop_2.0.7_all.deb not found next to this script or on JOS_DEBS." >&2
    exit 1
fi

TMP_DIR="$(mktemp -d /tmp/jos-setup.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "=== [1/3] Downloading & installing Google Chrome + Google Chrome Beta ==="
sudo apt-get update
sudo apt-get install -y curl
curl -fL --retry 3 -o "$TMP_DIR/google-chrome-stable_current_amd64.deb" \
    "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
curl -fL --retry 3 -o "$TMP_DIR/google-chrome-beta_current_amd64.deb" \
    "https://dl.google.com/linux/direct/google-chrome-beta_current_amd64.deb"
sudo apt-get install -y \
    "$TMP_DIR/google-chrome-stable_current_amd64.deb" \
    "$TMP_DIR/google-chrome-beta_current_amd64.deb"

echo "=== [2/3] Installing J_OS Desktop 2.0.7 (BASE + PULSE) & dependencies ==="
sudo apt-get install -y "$DEB"

echo "=== [3/3] Applying J_OS user config ==="
j-os-apply-user-config --force || true

echo ""
echo "=== Done! ==="
if ! gnome-extensions list --enabled 2>/dev/null | grep -Fxq "jonathan-desktop@j-os"; then
    echo "Log out and back in once so GNOME Shell loads the new extension:"
    echo "  gnome-session-quit --logout --no-prompt"
fi
