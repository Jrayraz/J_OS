#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$ROOT_DIR/.." && pwd)"
PKG_DIR="$ROOT_DIR/pkg"
EXT_DIR="$PKG_DIR/usr/share/gnome-shell/extensions/jonathan-desktop@j-os"
SCHEMA_XML="org.gnome.shell.extensions.jonathan-desktop.gschema.xml"
OUT_DEB="$ROOT_DIR/jos_prot05.deb"

# Clean Python bytecode artifacts before packaging
find "$PKG_DIR" -name '__pycache__' -exec rm -rf {} +
find "$PKG_DIR" -name '*.pyc' -delete

# Sync and strictly validate GSettings schema
cp -f "$EXT_DIR/schemas/$SCHEMA_XML" "$PKG_DIR/usr/share/glib-2.0/schemas/$SCHEMA_XML"
glib-compile-schemas --strict "$EXT_DIR/schemas"

# Enforce clean permissions across maintainer scripts, launchers, and helpers
chmod 0755 \
    "$PKG_DIR/DEBIAN/preinst" \
    "$PKG_DIR/DEBIAN/postinst" \
    "$PKG_DIR/DEBIAN/prerm" \
    "$PKG_DIR/DEBIAN/postrm" \
    "$PKG_DIR/usr/bin/"* \
    "$EXT_DIR/start.sh" \
    "$EXT_DIR/"*-helper.py \
    "$EXT_DIR/pulse-news-server.py"

chmod 0644 \
    "$PKG_DIR/DEBIAN/control" \
    "$PKG_DIR/etc/dconf/db/jos.d/"* \
    "$PKG_DIR/etc/xdg/autostart/"*.desktop \
    "$PKG_DIR/usr/share/applications/"*.desktop \
    "$EXT_DIR/extension.js" \
    "$EXT_DIR/prefs.js" \
    "$EXT_DIR/lib/"*.js \
    "$EXT_DIR/widgets/"*.js \
    "$EXT_DIR/jos_theme.py" \
    "$EXT_DIR/jos_alarm_audio.py" \
    "$EXT_DIR/gcal_sync.py" \
    "$EXT_DIR/metadata.json" \
    "$EXT_DIR/stylesheet.css" \
    "$EXT_DIR/schemas/$SCHEMA_XML" \
    "$PKG_DIR/usr/share/glib-2.0/schemas/$SCHEMA_XML"

dpkg-deb --build --root-owner-group "$PKG_DIR" "$OUT_DEB"
cp -f "$OUT_DEB" "$PROJECT_ROOT/jos_prot05.deb"
cp -f "$OUT_DEB" "/tmp/jos_prot05.deb"
chmod 0644 "$OUT_DEB" "$PROJECT_ROOT/jos_prot05.deb" "/tmp/jos_prot05.deb"

echo "Built packages:"
sha256sum "$OUT_DEB" "$PROJECT_ROOT/jos_prot05.deb" "/tmp/jos_prot05.deb"
