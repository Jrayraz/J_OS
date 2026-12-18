#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_DIR="$ROOT_DIR/pkg"
EXT_DIR="$PKG_DIR/usr/share/gnome-shell/extensions/jonathan-desktop@j-os"
SCHEMA_XML="org.gnome.shell.extensions.jonathan-desktop.gschema.xml"
OUT_DEB="$ROOT_DIR/j-os-desktop_2.0.7_all.deb"

# 1. Keep system glib schema copy strictly identical to extension schema
cp -f "$EXT_DIR/schemas/$SCHEMA_XML" "$PKG_DIR/usr/share/glib-2.0/schemas/$SCHEMA_XML"

# 2. Strictly validate and compile extension GSettings schema
glib-compile-schemas --strict "$EXT_DIR/schemas"

# 3. Enforce clean Debian file permissions
chmod 0755 \
    "$PKG_DIR/DEBIAN/preinst" \
    "$PKG_DIR/DEBIAN/postinst" \
    "$PKG_DIR/DEBIAN/prerm" \
    "$PKG_DIR/DEBIAN/postrm" \
    "$PKG_DIR/usr/bin/j-os-apply-user-config" \
    "$PKG_DIR/usr/bin/j-os-onboard" \
    "$PKG_DIR/usr/bin/j-os-webapp" \
    "$PKG_DIR/usr/bin/j-os-pulse-bootstrap" \
    "$PKG_DIR/usr/bin/j-os-pulse-server" \
    "$PKG_DIR/usr/bin/j-os-pulse-webapp" \
    "$EXT_DIR/start.sh" \
    "$EXT_DIR/manager-helper.py" \
    "$EXT_DIR/onboard-helper.py" \
    "$EXT_DIR/scratch-helper.py" \
    "$EXT_DIR/terminal-helper.py" \
    "$EXT_DIR/pulse-bootstrap-helper.py" \
    "$EXT_DIR/pulse-news-server.py"
chmod 0644 "$PKG_DIR/DEBIAN/control"

# 4. Build versioned .deb package inside the new directory (never touches 2.0.6 debs)
dpkg-deb --build --root-owner-group "$PKG_DIR" "$OUT_DEB"
sha256sum "$OUT_DEB"
