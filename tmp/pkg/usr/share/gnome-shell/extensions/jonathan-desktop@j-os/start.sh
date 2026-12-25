#!/usr/bin/env bash
set -Eeuo pipefail
UUID='jonathan-desktop@j-os'
DING='ding@rastersoft.com'
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/j-os-desktop"
DING_MARKER="$STATE_DIR/ding-disabled-by-jos"

say(){ printf '%s\n' "$*"; }
has_ext(){ gnome-extensions list 2>/dev/null | grep -Fx "$1" >/dev/null; }
is_enabled(){ gnome-extensions list --enabled 2>/dev/null | grep -Fx "$1" >/dev/null; }
state(){ gnome-extensions info "$1" 2>/dev/null | sed -n 's/^  State: //p'; }

status(){
  say '=== J_OS DESKTOP STATUS ==='
  if has_ext "$UUID"; then
    gnome-extensions info "$UUID" | grep -E 'Enabled:|State:' || true
  else
    say 'J_OS: not recognized by this GNOME session'
  fi
  if has_ext "$DING"; then
    printf 'DING: '; is_enabled "$DING" && say 'enabled' || say 'disabled'
  else
    say 'DING: not installed'
  fi
}

turn_on(){
  has_ext "$UUID" || {
    say 'STOP: GNOME does not recognize J_OS yet.'
    say 'Log out and back in once, then run this start.sh again.'
    exit 2
  }
  mkdir -p "$STATE_DIR"
  CLASSIC_WS="$(gsettings get org.gnome.shell.extensions.jonathan-desktop ubuntu-classic-workspace-enabled 2>/dev/null || echo false)"
  if [[ "$CLASSIC_WS" != "true" ]] && has_ext "$DING" && is_enabled "$DING"; then
    gnome-extensions disable "$DING"
    : > "$DING_MARKER"
  fi
  gnome-extensions enable "$UUID"
  sleep 3
  if [[ "$(state "$UUID")" != 'ACTIVE' ]]; then
    say 'FAIL: J_OS did not reach ACTIVE state.'
    gnome-extensions info "$UUID" || true
    gnome-extensions disable "$UUID" 2>/dev/null || true
    if [[ -f "$DING_MARKER" ]] && has_ext "$DING"; then
      gnome-extensions enable "$DING" 2>/dev/null || true
      rm -f "$DING_MARKER"
    fi
    exit 1
  fi
  say 'J_OS DESKTOP: ON'
}

turn_off(){
  if has_ext "$UUID"; then gnome-extensions disable "$UUID" 2>/dev/null || true; fi
  if [[ -f "$DING_MARKER" ]] && has_ext "$DING"; then
    gnome-extensions enable "$DING" 2>/dev/null || true
    rm -f "$DING_MARKER"
  fi
  say 'J_OS DESKTOP: OFF'
}

case "${1:-toggle}" in
  on|--on|start) turn_on ;;
  off|--off|stop) turn_off ;;
  status|--status) status ;;
  toggle)
    if is_enabled "$UUID" && [[ "$(state "$UUID")" == 'ACTIVE' ]]; then turn_off; else turn_on; fi
    ;;
  *) say 'Usage: start.sh [toggle|on|off|status]'; exit 2 ;;
esac
