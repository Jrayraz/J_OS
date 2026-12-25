#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF_SRC="$SCRIPT_DIR/sinowealth-mouse.conf"
CONF_DST="/etc/modprobe.d/sinowealth-mouse.conf"

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0"
    exit 1
fi

install -m 0644 "$CONF_SRC" "$CONF_DST"
echo "Installed $CONF_DST"

# Ensure USB HID drivers are always restored even if anything fails
restore_hid() {
    modprobe usbhid 2>/dev/null || true
    modprobe hid_generic 2>/dev/null || true
    modprobe hid_logitech_dj 2>/dev/null || true
    modprobe hid_logitech_hidpp 2>/dev/null || true
}
trap restore_hid EXIT

echo "Reloading usbhid module (USB mouse/kbd will pause ~1s; laptop keyboard/touchpad unaffected)..."
modprobe -r hid_logitech_hidpp hid_logitech_dj hid_generic usbhid 2>/dev/null || true
sleep 0.5
restore_hid
trap - EXIT

echo -n "Active usbhid quirks: "
cat /sys/module/usbhid/parameters/quirks

echo "Updating initramfs so quirk persists across reboots..."
update-initramfs -u

echo "Done! You can now plug in the Sinowealth mouse."
