#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RULE_SRC="$SCRIPT_DIR/99-sinowealth-mouse.rules"
RULE_DST="/etc/udev/rules.d/99-sinowealth-mouse.rules"

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0"
    exit 1
fi

install -m 0644 "$RULE_SRC" "$RULE_DST"
udevadm control --reload-rules
udevadm trigger --subsystem-match=hidraw --attr-match=idVendor=258a --attr-match=idProduct=1007
udevadm trigger --subsystem-match=usb --attr-match=idVendor=258a --attr-match=idProduct=1007

echo "Installed $RULE_DST and reloaded udev."
ls -la /dev/hidraw*
