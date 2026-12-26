#!/usr/bin/env bash
# Read-only post-install live session smoke test for J_OS Desktop (Prot05).
# Run after `sudo apt install /tmp/jos_prot05.deb` and logging back into GNOME.
#
# Usage:
#   ./scripts/smoke-test-jos.sh [--since "15 minutes ago"]

set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_UUID="jonathan-desktop@j-os"
EXT_DIR="/usr/share/gnome-shell/extensions/$EXT_UUID"
SCHEMA="org.gnome.shell.extensions.jonathan-desktop"
BUILT_DEB="$ROOT_DIR/prot05/jos_prot05.deb"
SINCE="15 minutes ago"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --since)
            SINCE="${2:-15 minutes ago}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--since \"15 minutes ago\"]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

PASS=0
WARN=0
FAIL=0

ok()   { echo "  [PASS] $*"; PASS=$((PASS + 1)); }
warn() { echo "  [WARN] $*"; WARN=$((WARN + 1)); }
fail() { echo "  [FAIL] $*"; FAIL=$((FAIL + 1)); }

echo "=== J_OS Live Session Smoke Test ==="
echo "Host: $(hostname) | Session: ${XDG_SESSION_TYPE:-unknown} | Time: $(date '+%Y-%m-%d %H:%M:%S')"
echo

# 1. Package version check
echo "1. Package Version"
INSTALLED_VER="$(dpkg-query -W -f='${Version}' j-os-desktop 2>/dev/null || echo 'not-installed')"
BUILT_VER=""
if [[ -f "$BUILT_DEB" ]]; then
    BUILT_VER="$(dpkg-deb -f "$BUILT_DEB" Version 2>/dev/null || true)"
fi

if [[ "$INSTALLED_VER" == "not-installed" ]]; then
    fail "j-os-desktop is not installed"
elif [[ -n "$BUILT_VER" && "$INSTALLED_VER" != "$BUILT_VER" ]]; then
    warn "Installed j-os-desktop=$INSTALLED_VER differs from built deb=$BUILT_VER (run: sudo apt install /tmp/jos_prot05.deb)"
else
    ok "j-os-desktop=$INSTALLED_VER matches built deb"
fi

# 2. GNOME Shell extension status
echo
echo "2. GNOME Shell Extension"
if command -v gnome-extensions >/dev/null 2>&1; then
    EXT_INFO="$(gnome-extensions info "$EXT_UUID" 2>/dev/null || true)"
    EXT_STATE="$(printf '%s\n' "$EXT_INFO" | awk -F': ' '/State:/ {print $2; exit}')"
    EXT_VER="$(printf '%s\n' "$EXT_INFO" | awk -F': ' '/Version:/ {print $2; exit}')"
    if [[ "$EXT_STATE" == "ACTIVE" || "$EXT_STATE" == "ENABLED" ]]; then
        ok "$EXT_UUID state=$EXT_STATE (loaded=${EXT_VER:-?})"
        if [[ -n "$EXT_VER" && "$INSTALLED_VER" != "not-installed" && "$EXT_VER" != *"$INSTALLED_VER"* ]]; then
            warn "GNOME Shell is still running loaded version '$EXT_VER' while disk has '$INSTALLED_VER' (log out and back in to reload)"
        fi
    elif [[ -z "$EXT_STATE" ]]; then
        warn "$EXT_UUID state unavailable (no active GNOME Shell D-Bus session?)"
    else
        fail "$EXT_UUID state=$EXT_STATE"
    fi
else
    warn "gnome-extensions CLI not found"
fi

# 3. Recent GNOME Shell journal errors for J_OS
echo
echo "3. Extension Journal Errors (since '$SINCE')"
if command -v journalctl >/dev/null 2>&1; then
    ERR_LINES="$(journalctl --user -b --since "$SINCE" --no-pager 2>/dev/null \
        | grep -iE "jonathan-desktop" \
        | grep -iE "JS ERROR|TypeError|ReferenceError|SyntaxError|Gjs-CRITICAL|Error:" || true)"
    if [[ -z "$ERR_LINES" ]]; then
        ok "0 jonathan-desktop JS errors in user journal since '$SINCE'"
    else
        ERR_COUNT="$(printf '%s\n' "$ERR_LINES" | wc -l)"
        fail "$ERR_COUNT jonathan-desktop error line(s) found:"
        printf '%s\n' "$ERR_LINES" | tail -n 10 | sed 's/^/         /'
    fi
else
    warn "journalctl not available"
fi

# 4. GSettings & WS3 Dash filter check
echo
echo "4. J_OS GSettings & WS3 System Workspace"
SCHEMAS="$(gsettings list-schemas 2>/dev/null || true)"
if command -v gsettings >/dev/null 2>&1 && grep -Fxq "$SCHEMA" <<< "$SCHEMAS"; then
    SCHEMA_KEYS="$(gsettings list-keys "$SCHEMA" 2>/dev/null || true)"
    for key in master-enabled active-desktop chrome-workspace-enabled \
               ubuntu-classic-workspace-enabled desktop-app-groups-enabled \
               clock-calendar-enabled control-center-enabled \
               webapp-freeze-reclaim-enabled overview-desktop-isolation-enabled; do
        if grep -Fxq "$key" <<< "$SCHEMA_KEYS"; then
            val="$(gsettings get "$SCHEMA" "$key" 2>/dev/null || echo '?')"
            echo "         $key = $val"
        fi
    done

    MASTER_ON="$(gsettings get "$SCHEMA" master-enabled 2>/dev/null || echo false)"
    if [[ "$MASTER_ON" == "true" ]]; then
        ok "master-enabled is true"
    else
        warn "master-enabled is $MASTER_ON"
    fi

    WS3_ON="$(gsettings get "$SCHEMA" chrome-workspace-enabled 2>/dev/null || echo false)"
    WS3_DESKTOP="$(gsettings get "$SCHEMA" chrome-desktop-id 2>/dev/null | tr -d "'" || true)"
    FAVS="$(gsettings get org.gnome.shell favorite-apps 2>/dev/null || echo '[]')"
    if [[ "$WS3_ON" == "true" && -n "$WS3_DESKTOP" ]]; then
        if printf '%s' "$FAVS" | grep -Fq "'$WS3_DESKTOP'"; then
            warn "$WS3_DESKTOP is still in org.gnome.shell favorite-apps (expected dropped when WS3 system workspace is active)"
        else
            ok "$WS3_DESKTOP is dropped from Dash favorite-apps"
        fi
    fi
else
    fail "GSettings schema $SCHEMA not compiled/installed"
fi

# 5. Installed CLI launchers & extension helpers
echo
echo "5. Installed Launchers & Helpers"
MISSING=()
for bin in \
    /usr/bin/j-os-apply-user-config \
    /usr/bin/j-os-onboard \
    /usr/bin/j-os-pulse-bootstrap \
    /usr/bin/j-os-pulse-server \
    /usr/bin/j-os-pulse-webapp \
    /usr/bin/j-os-alarm-alert \
    /usr/bin/j-os-net-ctl \
    /usr/bin/j-os-systemd-ctl \
    /usr/bin/j-os-cron-ctl \
    /usr/bin/j-os-update-ctl \
    /usr/bin/j-os-cpu-ctl \
    /usr/bin/j-os-cpu-tuner \
    /usr/bin/j-os-security-vault \
    /usr/bin/j-os-hw-ctl \
    /usr/bin/j-os-hw-inspector \
    /usr/bin/j-os-radar \
    "$EXT_DIR/start.sh" \
    "$EXT_DIR/pulse-news-server.py" \
    "$EXT_DIR/clock-calendar-helper.py" \
    "$EXT_DIR/memory-manager-helper.py" \
    "$EXT_DIR/network-manager-helper.py" \
    "$EXT_DIR/system-debugger-helper.py" \
    "$EXT_DIR/systemd-manager-helper.py" \
    "$EXT_DIR/cron-manager-helper.py" \
    "$EXT_DIR/system-update-helper.py" \
    "$EXT_DIR/cpu-tuner-helper.py" \
    "$EXT_DIR/security-vault-helper.py" \
    "$EXT_DIR/hardware-inspector-helper.py" \
    "$EXT_DIR/jonathan-dar-helper.py" \
    "$EXT_DIR/alarm-alert-helper.py"; do
    if [[ ! -x "$bin" ]]; then
        MISSING+=("$bin")
    fi
done

if [[ ${#MISSING[@]} -eq 0 ]]; then
    ok "All 30 core J_OS launchers and helper scripts are present and executable"
else
    fail "Missing or non-executable J_OS files (${#MISSING[@]}): ${MISSING[*]}"
fi

# 6. PULSE local server status (informational when on BASE)
echo
echo "6. PULSE Local News Server"
if curl -fsS --max-time 2 http://127.0.0.1:17420/ >/dev/null 2>&1; then
    ok "PULSE loopback server responding on 127.0.0.1:17420"
else
    ACTIVE_DESKTOP="$(gsettings get "$SCHEMA" active-desktop 2>/dev/null | tr -d "'" || echo 'base')"
    if [[ "$ACTIVE_DESKTOP" == "pulse" ]]; then
        fail "active-desktop=pulse but 127.0.0.1:17420 is not responding"
    else
        ok "PULSE server idle (active-desktop=$ACTIVE_DESKTOP)"
    fi
fi

echo
echo "=== Summary: $PASS passed, $WARN warning(s), $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
