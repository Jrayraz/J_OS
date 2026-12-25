#!/usr/bin/env python3
"""
J_OS System Debugger (prot04-beta)
Interactive graphical journalctl log search, service inspector, and 7-step
guided Linux diagnostics assistant.

Design principles:
- Uses argv-only subprocess calls (never shell=True) for safety.
- Runs journalctl and diagnostic probes off the GTK main thread so the UI
  never blocks the GNOME desktop.
- Strictly separates Confirmed Errors from Possible Causes / Explanations.
- Never automatically executes destructive repair commands; offered in-app
  diagnostic actions are strictly read-only inspection commands.
"""

import argparse
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

try:
    import jos_theme
except Exception:
    jos_theme = None

DATA_DIR = Path.home() / ".local" / "share" / "j-os"
SAVED_SEARCHES_FILE = DATA_DIR / "debugger-searches.json"

PRIORITY_LABELS = {
    0: ("EMERG", "err"),
    1: ("ALERT", "err"),
    2: ("CRIT", "err"),
    3: ("ERR", "err"),
    4: ("WARN", "warn"),
    5: ("NOTICE", "norm"),
    6: ("INFO", "norm"),
    7: ("DEBUG", "dim"),
}

TIME_RANGES = [
    ("Last 15 minutes", "15 minutes ago"),
    ("Last 1 hour", "1 hour ago"),
    ("Last 6 hours", "6 hours ago"),
    ("Last 24 hours", "24 hours ago"),
    ("Today", "today"),
    ("Last 7 days", "7 days ago"),
    ("All time in boot", ""),
]

SEVERITY_FILTERS = [
    ("All severities (0-7)", "7"),
    ("Info & higher (0-6)", "6"),
    ("Notice & higher (0-5)", "5"),
    ("Warning & higher (0-4)", "4"),
    ("Error & higher (0-3)", "3"),
    ("Critical & higher (0-2)", "2"),
]

# Problem categories for Guided Interactive Diagnostics.
# Every diagnostic action command is strictly read-only.
DIAGNOSTIC_CATEGORIES = [
    {
        "id": "desktop",
        "title": "Desktop & GNOME Shell",
        "summary": "Shell crashes, extension errors, Wayland/Mutter warnings, or frozen desktop panels.",
        "user_journal": True,
        "units": ["org.gnome.Shell@wayland.service", "org.gnome.Shell@x11.service", "gnome-session-binary"],
        "keywords": ["gnome-shell", "mutter", "jonathan-desktop", "wayland", "JS ERROR", "gjs", "clutter"],
        "priority": "4",
        "rules": [
            (r"JS ERROR|SyntaxError|TypeError|ReferenceError", "A GNOME Shell extension or JS module threw an unhandled runtime error.", "Inspect the exact stack trace in Supporting Evidence and check recent extension updates or `gnome-extensions list --enabled`."),
            (r"segfault|core-dump|SIGSEGV|SIGABRT", "A desktop session process terminated unexpectedly with a crash signal.", "Review coredump metadata and check GPU driver or recent package updates."),
            (r"libEGL|GLES|vulkan|drm|Failed to allocate|out of memory", "Graphics compositor or memory pressure affected rendering.", "Check GPU driver status and free RAM/VRAM before restarting the session."),
        ],
        "actions": [
            ("Enabled GNOME Extensions", ["gnome-extensions", "list", "--enabled"]),
            ("User Failed Services", ["systemctl", "--user", "--failed", "--no-pager"]),
            ("Session Environment", ["bash", "-c", "printf 'XDG_SESSION_TYPE=%s\\nDESKTOP=%s\\nWAYLAND_DISPLAY=%s\\n' \"$XDG_SESSION_TYPE\" \"$XDG_CURRENT_DESKTOP\" \"$WAYLAND_DISPLAY\""]),
        ],
    },
    {
        "id": "jos",
        "title": "J_OS Extension & Components",
        "summary": "J_OS widgets, workspace switching, webapp tiles, resource reclaim, or helper apps.",
        "user_journal": True,
        "units": ["org.gnome.Shell@wayland.service", "org.gnome.Shell@x11.service"],
        "keywords": ["jonathan-desktop", "J_OS", "j-os", "jos-", "ClockCalendar", "MemoryManager", "NetworkManager"],
        "priority": "6",
        "rules": [
            (r"jonathan-desktop.*(ERROR|Error|TypeError|ReferenceError|failed)", "The J_OS GNOME Shell extension logged an error.", "Expand the matching log entry to see the exact file and line number."),
            (r"gsettings|dconf|schema", "A GSettings schema key or dconf setting could not be read or applied.", "Verify schema compilation with `gsettings list-keys org.gnome.shell.extensions.jonathan-desktop`."),
            (r"pkexec|polkit|Permission denied", "A privileged helper action was cancelled or denied by polkit.", "Confirm authentication when prompted, or inspect `/usr/bin/j-os-net-ctl` permissions."),
        ],
        "actions": [
            ("J_OS Extension Info", ["gnome-extensions", "info", "jonathan-desktop@j-os"]),
            ("J_OS GSettings Values", ["gsettings", "list-recursively", "org.gnome.shell.extensions.jonathan-desktop"]),
            ("Installed j-os-desktop Package", ["dpkg", "-s", "j-os-desktop"]),
        ],
    },
    {
        "id": "audio",
        "title": "Audio & PipeWire / PulseAudio",
        "summary": "No sound, missing output/input devices, crackling audio, or Bluetooth audio drops.",
        "user_journal": True,
        "units": ["pipewire.service", "pipewire-pulse.service", "wireplumber.service"],
        "keywords": ["pipewire", "wireplumber", "alsa", "pulse", "bluetooth", "audio", "snd_"],
        "priority": "4",
        "rules": [
            (r"xrun|underrun|buffer", "Audio buffer underruns occurred, which can cause stuttering or crackles.", "Check CPU load and active sample-rate/quantum settings in PipeWire."),
            (r"bluez|a2dp|hfp|avrcp", "Bluetooth audio profile negotiation or link stability encountered an issue.", "Check Bluetooth controller status and paired audio codecs."),
            (r"No such device|failed to open|busy", "An ALSA or PipeWire audio device could not be opened or was busy.", "Verify active sinks and default device via `wpctl status`."),
        ],
        "actions": [
            ("PipeWire Status (wpctl)", ["wpctl", "status"]),
            ("Audio User Services", ["systemctl", "--user", "status", "pipewire", "wireplumber", "pipewire-pulse", "--no-pager"]),
            ("Playback Hardware (aplay -l)", ["aplay", "-l"]),
        ],
    },
    {
        "id": "network",
        "title": "Networking & Wi-Fi",
        "summary": "Dropped connections, DNS failures, DHCP timeouts, firewall blocks, or slow links.",
        "user_journal": False,
        "units": ["NetworkManager.service", "systemd-resolved.service", "wpa_supplicant.service", "ufw.service"],
        "keywords": ["NetworkManager", "dhcp", "dns", "wlan", "wlp", "enp", "eth", "link is down", "carrier", "resolved", "nft", "ufw"],
        "priority": "4",
        "rules": [
            (r"dhcp|lease|timed out", "DHCP address acquisition timed out or failed.", "Verify router/DHCP server reachability and link carrier status."),
            (r"dns|SERVFAIL|NXDOMAIN|resolved|name resolution", "DNS resolution failed or timed out.", "Check configured DNS servers via `resolvectl status`."),
            (r"deauth|disassoc|beacon|wpa|supplicant|carrier", "Wi-Fi association or physical link carrier dropped.", "Check signal strength, driver messages, and power-saving settings."),
        ],
        "actions": [
            ("Interfaces (ip -br addr)", ["ip", "-br", "addr"]),
            ("Routing Table (ip route)", ["ip", "route"]),
            ("DNS Status (resolvectl)", ["resolvectl", "status"]),
            ("Listening Sockets (ss -tulnp)", ["ss", "-tulnp"]),
        ],
    },
    {
        "id": "storage",
        "title": "Storage & Disk / Filesystems",
        "summary": "I/O errors, read-only mounts, full partitions, SMART warnings, or slow disk access.",
        "user_journal": False,
        "units": ["systemd-fsck-root.service", "udisks2.service"],
        "keywords": ["ext4", "btrfs", "nvme", "ata", "sda", "I/O error", "read-only", "No space left", "SMART", "fsck", "mount"],
        "priority": "4",
        "rules": [
            (r"No space left|ENOSPC|disk full", "A filesystem ran out of free blocks or inodes.", "Inspect `df -h` and `df -i` to locate full mountpoints."),
            (r"I/O error|blk_update_request|nvme.*timeout|UNC|medium error", "Kernel reported block-layer I/O errors on a storage device.", "Back up important data promptly and inspect drive SMART health."),
            (r"Remounting filesystem read-only|EXT4-fs error|BTRFS error", "Filesystem integrity protection detected corruption or metadata errors.", "Avoid heavy writes and plan an offline `fsck` from recovery media."),
        ],
        "actions": [
            ("Disk Free Space (df -h)", ["df", "-h"]),
            ("Inode Usage (df -i)", ["df", "-i"]),
            ("Block Devices (lsblk -f)", ["lsblk", "-f"]),
        ],
    },
    {
        "id": "memory",
        "title": "Memory & OOM / Swap Pressure",
        "summary": "Out-of-memory kills, heavy swapping, sluggishness under load, or browser crashes.",
        "user_journal": False,
        "units": ["systemd-oomd.service"],
        "keywords": ["Out of memory", "oom-killer", "Killed process", "oomd", "page allocation failure", "swap", "memory pressure"],
        "priority": "4",
        "rules": [
            (r"Out of memory|oom-killer|Killed process|systemd-oomd", "The kernel OOM killer or systemd-oomd terminated a process due to memory exhaustion.", "Check which process was killed in Supporting Evidence and inspect top consumers in J_OS Memory Manager."),
            (r"page allocation failure", "Kernel failed to satisfy a contiguous memory allocation.", "Check available RAM, swap capacity, and `vm.swappiness` settings."),
        ],
        "actions": [
            ("Memory & Swap (free -h)", ["free", "-h"]),
            ("Memory Pressure (PSI)", ["cat", "/proc/pressure/memory"]),
            ("Top Memory Processes", ["ps", "-eo", "pid,ppid,user,%mem,rss,comm", "--sort=-rss", "--no-headers"]),
        ],
    },
    {
        "id": "boot",
        "title": "Boot & Failed Systemd Services",
        "summary": "Failed startup units, slow boot times, or background daemons restarting in a loop.",
        "user_journal": False,
        "units": [],
        "keywords": ["Failed to start", "Main process exited", "failed with result", "dependency failed", "timeout"],
        "priority": "3",
        "rules": [
            (r"Failed to start|failed with result", "One or more systemd services failed during boot or runtime.", "Inspect `systemctl --failed` and click into each failing unit's status."),
            (r"Start request repeated too quickly|Scheduled restart job", "A service is crash-looping and hitting systemd's restart rate limit.", "Examine the preceding log lines for the root configuration or dependency error."),
        ],
        "actions": [
            ("Failed System Services", ["systemctl", "--failed", "--no-pager"]),
            ("Failed User Services", ["systemctl", "--user", "--failed", "--no-pager"]),
            ("Boot Timing (systemd-analyze)", ["systemd-analyze", "blame"]),
        ],
    },
    {
        "id": "graphics",
        "title": "Graphics & Display / GPU",
        "summary": "Screen flicker, GPU hangs, external monitor issues, or DRM/KMS driver errors.",
        "user_journal": False,
        "units": ["gdm.service"],
        "keywords": ["drm", "i915", "xe", "amdgpu", "nvidia", "nouveau", "GPU HANG", "modeset", "EDID", "atomic commit"],
        "priority": "4",
        "rules": [
            (r"GPU HANG|ring.*timeout|resetting chip|gpu reset", "The GPU driver detected a hardware/shader hang and triggered a reset.", "Note which application was running at that timestamp and check kernel/Mesa driver versions."),
            (r"EDID|connector|atomic commit|modeset", "Display mode negotiation or monitor connector signalling encountered an error.", "Check cable connections, refresh rate settings, and display scaling."),
        ],
        "actions": [
            ("PCI Graphics Adapters", ["lspci", "-nnk"]),
            ("Kernel & Graphics Info", ["uname", "-a"]),
            ("DRM Connectors", ["bash", "-c", "for f in /sys/class/drm/card*-*/status; do [ -e \"$f\" ] && printf '%s: %s\\n' \"$f\" \"$(cat \"$f\")\"; done"]),
        ],
    },
]


def parse_search_query(query: str) -> list[str]:
    """Split a search query into terms, preserving double-quoted phrases."""
    query = (query or "").strip()
    if not query:
        return []
    terms = []
    for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'|(\S+)', query):
        tok = m.group(1) or m.group(2) or m.group(3)
        if tok:
            terms.append(tok)
    return terms


def format_timestamp(usec_val) -> str:
    try:
        ts = int(usec_val) / 1_000_000.0
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def normalize_entry(raw: dict) -> dict:
    prio_raw = raw.get("PRIORITY", "6")
    try:
        prio = int(prio_raw)
    except Exception:
        prio = 6
    prio_label, prio_tag = PRIORITY_LABELS.get(prio, (str(prio), "norm"))

    msg = raw.get("MESSAGE", "")
    if isinstance(msg, list):
        try:
            msg = bytes(msg).decode("utf-8", errors="replace")
        except Exception:
            msg = str(msg)
    elif msg is None:
        msg = ""
    else:
        msg = str(msg)

    unit = (
        raw.get("_SYSTEMD_UNIT")
        or raw.get("_SYSTEMD_USER_UNIT")
        or raw.get("UNIT")
        or raw.get("USER_UNIT")
        or raw.get("SYSLOG_IDENTIFIER")
        or "-"
    )
    proc = raw.get("_COMM") or raw.get("SYSLOG_IDENTIFIER") or "-"
    pid = str(raw.get("_PID") or raw.get("SYSLOG_PID") or "")
    ts = format_timestamp(raw.get("__REALTIME_TIMESTAMP"))
    cursor = str(raw.get("__CURSOR") or "")
    boot_id = str(raw.get("_BOOT_ID") or "")

    return {
        "timestamp": ts,
        "usec": int(raw.get("__REALTIME_TIMESTAMP") or 0),
        "unit": str(unit),
        "process": str(proc),
        "pid": pid,
        "priority": prio,
        "severity": prio_label,
        "severity_tag": prio_tag,
        "message": msg,
        "cursor": cursor,
        "boot_id": boot_id,
        "count": 1,
        "raw": raw,
    }


def list_boots() -> list[tuple[str, str]]:
    """Return list of (display_label, boot_arg) from journalctl --list-boots."""
    items = [("Current boot (0)", "0"), ("All boots", "__ALL__")]
    try:
        cp = subprocess.run(
            ["journalctl", "--list-boots", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if cp.returncode == 0:
            lines = [ln.strip() for ln in cp.stdout.splitlines() if ln.strip()]
            # Most recent boots first (skip index 0 already added, keep up to 15)
            for ln in reversed(lines):
                parts = ln.split()
                if len(parts) >= 3:
                    idx = parts[0]
                    boot_hash = parts[1][:8]
                    rest = " ".join(parts[2:])
                    if idx == "0":
                        items[0] = (f"Current boot (0) · {rest[:38]}", "0")
                    else:
                        items.append((f"Boot {idx} ({boot_hash}) · {rest[:32]}", idx))
                if len(items) >= 18:
                    break
    except Exception:
        pass
    return items


def query_journal(
    *,
    query: str = "",
    case_sensitive: bool = False,
    use_regex: bool = False,
    since: str = "1 hour ago",
    boot: str = "0",
    unit: str = "",
    process: str = "",
    max_priority: str = "7",
    user_only: bool = False,
    limit: int = 800,
) -> tuple[list[dict], str]:
    """Query journalctl safely via argv and apply term/phrase/process filtering."""
    cmd = ["journalctl", "-o", "json", "--no-pager"]
    if user_only:
        cmd.append("--user")
    if boot and boot != "__ALL__":
        cmd.extend(["-b", boot])
    if since:
        cmd.extend(["--since", since])
    if unit.strip():
        cmd.extend(["-u", unit.strip()])
    if max_priority and max_priority in ("0", "1", "2", "3", "4", "5", "6", "7"):
        cmd.extend(["-p", f"0..{max_priority}"])

    # Fetch slightly more lines if we are going to filter in Python so results aren't empty
    terms = parse_search_query(query)
    proc_filter = process.strip()
    fetch_cap = max(limit * 4, 2500) if (terms or proc_filter) else max(limit, 500)
    cmd.extend(["-n", str(min(fetch_cap, 8000))])

    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return [], "journalctl binary was not found on this system."
    except subprocess.TimeoutExpired:
        return [], "journalctl query timed out (try narrowing time range or unit)."
    except Exception as exc:
        return [], f"Failed to execute journalctl: {exc}"

    if cp.returncode != 0 and not cp.stdout.strip():
        err = (cp.stderr or "").strip() or f"journalctl exited with status {cp.returncode}"
        return [], err

    compiled_re = None
    if use_regex and query.strip():
        try:
            flags = 0 if case_sensitive else re.IGNORECASE
            compiled_re = re.compile(query.strip(), flags)
        except re.error as exc:
            return [], f"Invalid regular expression: {exc}"

    entries = []
    for line in cp.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except Exception:
            continue
        item = normalize_entry(raw)

        if proc_filter:
            pf_cmp = proc_filter if case_sensitive else proc_filter.lower()
            hay_p = f"{item['process']} {item['unit']}"
            if not case_sensitive:
                hay_p = hay_p.lower()
            if pf_cmp not in hay_p:
                continue

        if compiled_re is not None:
            hay = f"{item['unit']} {item['process']} {item['message']}"
            if not compiled_re.search(hay):
                continue
        elif terms:
            hay = f"{item['unit']} {item['process']} {item['pid']} {item['message']}"
            if not case_sensitive:
                hay_cmp = hay.lower()
                if not all(t.lower() in hay_cmp for t in terms):
                    continue
            else:
                if not all(t in hay for t in terms):
                    continue

        entries.append(item)

    if len(entries) > limit:
        entries = entries[-limit:]
    return entries, ""


def apply_dedup_grouping(entries: list[dict], group_repeated: bool, filter_duplicates: bool) -> list[dict]:
    """Group consecutive/repeated messages or filter duplicate messages cleanly."""
    if not group_repeated and not filter_duplicates:
        return entries

    if filter_duplicates:
        seen = set()
        out = []
        for e in entries:
            key = (e["unit"], e["process"], e["severity"], e["message"].strip())
            if key in seen:
                continue
            seen.add(key)
            copy = dict(e)
            copy["count"] = 1
            out.append(copy)
        return out

    # Group repeated messages across the result set while preserving latest timestamp
    buckets: dict[tuple, dict] = {}
    order: list[tuple] = []
    for e in entries:
        key = (e["unit"], e["process"], e["severity"], e["message"].strip())
        if key not in buckets:
            copy = dict(e)
            copy["count"] = 1
            buckets[key] = copy
            order.append(key)
        else:
            buckets[key]["count"] += 1
            buckets[key]["timestamp"] = e["timestamp"]
            buckets[key]["cursor"] = e["cursor"]
    return [buckets[k] for k in order]


def fetch_surrounding_entries(entry: dict, radius: int = 8, user_only: bool = False) -> list[dict]:
    """Fetch log entries around the selected entry's timestamp/boot."""
    usec = entry.get("usec") or 0
    boot_id = entry.get("boot_id") or ""
    if not usec:
        return []
    center_sec = usec / 1_000_000.0
    since_dt = datetime.datetime.fromtimestamp(max(0, center_sec - 30)).strftime("%Y-%m-%d %H:%M:%S")
    until_dt = datetime.datetime.fromtimestamp(center_sec + 30).strftime("%Y-%m-%d %H:%M:%S")

    cmd = ["journalctl", "-o", "json", "--no-pager", "--since", since_dt, "--until", until_dt, "-n", "120"]
    if user_only:
        cmd.append("--user")
    if boot_id:
        cmd.extend(["-b", boot_id])
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        parsed = []
        for ln in cp.stdout.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                parsed.append(normalize_entry(json.loads(ln)))
            except Exception:
                pass
        if not parsed:
            return []
        # Find nearest index by cursor or timestamp
        idx = 0
        target_cursor = entry.get("cursor", "")
        if target_cursor:
            for i, p in enumerate(parsed):
                if p.get("cursor") == target_cursor:
                    idx = i
                    break
            else:
                idx = min(range(len(parsed)), key=lambda i: abs(parsed[i]["usec"] - usec))
        else:
            idx = min(range(len(parsed)), key=lambda i: abs(parsed[i]["usec"] - usec))
        lo = max(0, idx - radius)
        hi = min(len(parsed), idx + radius + 1)
        return parsed[lo:hi]
    except Exception:
        return []


def inspect_systemd_unit(unit_name: str) -> str:
    """Safely inspect systemd service status (tries system, then user scope)."""
    unit_name = (unit_name or "").strip()
    if not unit_name or unit_name == "-":
        return "No systemd unit is associated with this log entry."
    outputs = []
    for label, cmd in [
        ("System unit", ["systemctl", "status", "--no-pager", "--full", unit_name]),
        ("User unit", ["systemctl", "--user", "status", "--no-pager", "--full", unit_name]),
    ]:
        try:
            cp = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            text = (cp.stdout or "") + (("\n" + cp.stderr) if cp.stderr else "")
            if text.strip() and "could not be found" not in text.lower():
                outputs.append(f"=== {label}: {unit_name} ===\n{text.strip()}")
        except Exception as exc:
            outputs.append(f"=== {label} error ===\n{exc}")
    if not outputs:
        return f"Unit '{unit_name}' was not found in system or user systemd instances (it may be a syslog identifier rather than a systemd unit)."
    return "\n\n".join(outputs)


def list_systemd_units(user_scope: bool = False) -> list[dict]:
    """List systemd services with load/active/sub state and description."""
    cmd = ["systemctl"]
    if user_scope:
        cmd.append("--user")
    cmd.extend(["list-units", "--type=service", "--all", "--no-pager", "--no-legend", "--plain"])
    rows = []
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        for ln in cp.stdout.splitlines():
            parts = ln.strip().split(None, 4)
            if len(parts) >= 4:
                rows.append({
                    "unit": parts[0],
                    "load": parts[1],
                    "active": parts[2],
                    "sub": parts[3],
                    "description": parts[4] if len(parts) > 4 else "",
                    "scope": "user" if user_scope else "system",
                })
    except Exception:
        pass
    # Put failed units at top
    rows.sort(key=lambda r: (0 if r["active"] == "failed" else (1 if r["active"] == "active" else 2), r["unit"]))
    return rows


def run_guided_diagnostic(category: dict, since: str = "24 hours ago", boot: str = "0") -> dict:
    """Execute read-only journal search for a diagnostic category and classify findings."""
    cmd = ["journalctl", "-o", "json", "--no-pager", "-n", "1200"]
    if category.get("user_journal"):
        cmd.append("--user")
    if boot and boot != "__ALL__":
        cmd.extend(["-b", boot])
    if since:
        cmd.extend(["--since", since])
    prio = category.get("priority", "4")
    if prio:
        cmd.extend(["-p", f"0..{prio}"])

    entries = []
    err_msg = ""
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        units_lower = [u.lower() for u in category.get("units", [])]
        kws_lower = [k.lower() for k in category.get("keywords", [])]
        for ln in cp.stdout.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                e = normalize_entry(json.loads(ln))
            except Exception:
                continue
            hay = f"{e['unit']} {e['process']} {e['message']}".lower()
            unit_hit = any(u in e["unit"].lower() for u in units_lower) if units_lower else False
            kw_hit = any(k in hay for k in kws_lower) if kws_lower else False
            if (not units_lower and not kws_lower) or unit_hit or kw_hit:
                entries.append(e)
    except Exception as exc:
        err_msg = str(exc)

    confirmed_errors = [e for e in entries if e["priority"] <= 3]
    warnings = [e for e in entries if e["priority"] == 4]

    possible_causes = []
    seen_causes = set()
    for pat, cause_text, suggestion in category.get("rules", []):
        rx = re.compile(pat, re.IGNORECASE)
        matching = [e for e in entries if rx.search(f"{e['unit']} {e['process']} {e['message']}")]
        if matching and cause_text not in seen_causes:
            seen_causes.add(cause_text)
            possible_causes.append({
                "hypothesis": cause_text,
                "suggestion": suggestion,
                "match_count": len(matching),
                "sample": matching[-1],
            })

    return {
        "category": category,
        "error": err_msg,
        "entries": entries[-250:],
        "confirmed_errors": confirmed_errors[-120:],
        "warnings": warnings[-120:],
        "possible_causes": possible_causes,
    }


def load_saved_searches() -> list[dict]:
    try:
        if SAVED_SEARCHES_FILE.exists():
            data = json.loads(SAVED_SEARCHES_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def save_saved_searches(items: list[dict]):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SAVED_SEARCHES_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")
    except Exception:
        pass


class LogRowObject(GObject.Object):
    def __init__(self, entry: dict):
        super().__init__()
        self.entry = entry


class SystemDebuggerWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, initial_tab: str = "search"):
        super().__init__(application=app, title="J_OS System Debugger")
        self.add_css_class("jos-app")
        self.set_default_size(1220, 780)

        self._entries: list[dict] = []
        self._display_entries: list[dict] = []
        self._selected_entry: dict | None = None
        self._boots: list[tuple[str, str]] = list_boots()
        self._saved_searches: list[dict] = load_saved_searches()
        self._last_diag_result: dict | None = None
        self._query_token = 0

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(root)

        header = Adw.HeaderBar()
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        t_lbl = Gtk.Label(label="J_OS System Debugger")
        t_lbl.add_css_class("heading")
        s_lbl = Gtk.Label(label="Safe journalctl search, systemd inspection & guided diagnostics")
        s_lbl.add_css_class("caption")
        s_lbl.add_css_class("dim-label")
        title_box.append(t_lbl)
        title_box.append(s_lbl)
        header.set_title_widget(title_box)

        self._spinner = Gtk.Spinner()
        header.pack_start(self._spinner)

        self._export_btn = Gtk.Button(label="Export Report")
        self._export_btn.set_tooltip_text("Export current logs and diagnostics as a Markdown report")
        self._export_btn.connect("clicked", self._on_export_report)
        header.pack_end(self._export_btn)

        self._refresh_btn = Gtk.Button(label="Refresh")
        self._refresh_btn.connect("clicked", lambda _b: self._run_log_search())
        header.pack_end(self._refresh_btn)

        root.append(header)

        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self._stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        switcher_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        switcher_bar.set_halign(Gtk.Align.CENTER)
        switcher_bar.set_margin_top(6)
        switcher_bar.set_margin_bottom(4)
        switcher_bar.append(switcher)
        root.append(switcher_bar)

        self._stack.add_titled(self._build_search_tab(), "search", "Log Search")
        self._stack.add_titled(self._build_guided_tab(), "guided", "Guided Diagnostics")
        self._stack.add_titled(self._build_services_tab(), "services", "Service Inspector")

        root.append(self._stack)
        self._stack.set_vexpand(True)

        # Bottom status bar
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        status_bar.set_margin_start(12)
        status_bar.set_margin_end(12)
        status_bar.set_margin_top(4)
        status_bar.set_margin_bottom(6)
        self._status_label = Gtk.Label(label="Ready.")
        self._status_label.set_halign(Gtk.Align.START)
        self._status_label.set_hexpand(True)
        self._status_label.add_css_class("caption")
        status_bar.append(self._status_label)
        root.append(status_bar)

        if initial_tab in ("search", "guided", "services"):
            self._stack.set_visible_child_name(initial_tab)

        GLib.idle_add(self._initial_load)

    def _initial_load(self):
        self._run_log_search()
        self._refresh_services()
        return False

    # ------------------------------------------------------------------
    # TAB 1: LOG SEARCH
    # ------------------------------------------------------------------
    def _build_search_tab(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_margin_start(12)
        outer.set_margin_end(12)
        outer.set_margin_top(6)
        outer.set_margin_bottom(6)

        # Row 1: Search bar + Case / Regex / User Journal / Search button
        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._query_entry = Gtk.SearchEntry()
        self._query_entry.set_hexpand(True)
        self._query_entry.set_placeholder_text('Search logs: keywords, "exact phrase", or multiple terms…')
        self._query_entry.connect("activate", lambda _e: self._run_log_search())
        row1.append(self._query_entry)

        self._case_check = Gtk.CheckButton(label="Case-sensitive")
        row1.append(self._case_check)

        self._regex_check = Gtk.CheckButton(label="Regex")
        row1.append(self._regex_check)

        self._user_journal_check = Gtk.CheckButton(label="User session")
        self._user_journal_check.set_tooltip_text("Query user systemd journal (--user) instead of system journal")
        row1.append(self._user_journal_check)

        search_btn = Gtk.Button(label="Search")
        search_btn.add_css_class("suggested-action")
        search_btn.connect("clicked", lambda _b: self._run_log_search())
        row1.append(search_btn)

        outer.append(row1)

        # Row 2: Filters (Time, Boot, Severity, Unit, Process)
        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        self._time_dd = Gtk.DropDown.new_from_strings([t[0] for t in TIME_RANGES])
        self._time_dd.set_selected(1)  # Last 1 hour
        row2.append(self._time_dd)

        self._boot_dd = Gtk.DropDown.new_from_strings([b[0] for b in self._boots])
        self._boot_dd.set_selected(0)
        row2.append(self._boot_dd)

        self._sev_dd = Gtk.DropDown.new_from_strings([s[0] for s in SEVERITY_FILTERS])
        self._sev_dd.set_selected(0)
        row2.append(self._sev_dd)

        self._unit_entry = Gtk.Entry()
        self._unit_entry.set_placeholder_text("Service/unit (e.g. NetworkManager)")
        self._unit_entry.set_width_chars(20)
        self._unit_entry.connect("activate", lambda _e: self._run_log_search())
        row2.append(self._unit_entry)

        self._proc_entry = Gtk.Entry()
        self._proc_entry.set_placeholder_text("Process (e.g. gnome-shell)")
        self._proc_entry.set_width_chars(18)
        self._proc_entry.connect("activate", lambda _e: self._run_log_search())
        row2.append(self._proc_entry)

        outer.append(row2)

        # Row 3: Grouping, Duplicates, Saved Searches
        row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._group_check = Gtk.CheckButton(label="Group repeated messages")
        self._group_check.connect("toggled", lambda _c: self._rebuild_log_model())
        row3.append(self._group_check)

        self._dedup_check = Gtk.CheckButton(label="Filter duplicates")
        self._dedup_check.connect("toggled", lambda _c: self._rebuild_log_model())
        row3.append(self._dedup_check)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        row3.append(sep)

        saved_lbl = Gtk.Label(label="Saved:")
        saved_lbl.add_css_class("dim-label")
        row3.append(saved_lbl)

        self._saved_dd = Gtk.DropDown.new_from_strings(self._saved_search_labels())
        self._saved_dd.connect("notify::selected", self._on_saved_search_selected)
        row3.append(self._saved_dd)

        save_btn = Gtk.Button(label="Save Search")
        save_btn.connect("clicked", self._on_save_search)
        row3.append(save_btn)

        del_saved_btn = Gtk.Button(label="Delete Saved")
        del_saved_btn.connect("clicked", self._on_delete_saved_search)
        row3.append(del_saved_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        row3.append(spacer)

        self._count_lbl = Gtk.Label(label="0 entries")
        self._count_lbl.add_css_class("caption")
        self._count_lbl.add_css_class("dim-label")
        row3.append(self._count_lbl)

        outer.append(row3)

        # Main split: top log list, bottom detail & surrounding entries inspector
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        paned.set_vexpand(True)
        paned.set_position(410)

        # Log ListBox (scrolled) with clean aligned columns & right-click context menu
        list_scroll = Gtk.ScrolledWindow()
        list_scroll.set_vexpand(True)
        list_scroll.set_hexpand(True)

        list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Column header row
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hdr.set_margin_start(8)
        hdr.set_margin_end(8)
        hdr.set_margin_top(4)
        hdr.set_margin_bottom(4)
        for text, width in [
            ("Timestamp", 160),
            ("Severity", 72),
            ("Service / Unit", 190),
            ("Process (PID)", 145),
            ("Message", 300),
        ]:
            lbl = Gtk.Label(label=text, xalign=0)
            lbl.set_size_request(width, -1)
            lbl.add_css_class("caption")
            lbl.add_css_class("heading")
            if text == "Message":
                lbl.set_hexpand(True)
            hdr.append(lbl)
        list_container.append(hdr)
        list_container.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        self._log_listbox = Gtk.ListBox()
        self._log_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._log_listbox.connect("row-selected", self._on_log_row_selected)
        list_scroll.set_child(self._log_listbox)
        list_container.append(list_scroll)
        paned.set_start_child(list_container)

        # Bottom details panel
        detail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        detail_box.set_margin_top(6)

        d_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        d_title = Gtk.Label(label="Selected Log Details & Context", xalign=0)
        d_title.add_css_class("heading")
        d_title.set_hexpand(True)
        d_actions.append(d_title)

        self._btn_context = Gtk.Button(label="Surrounding Logs")
        self._btn_context.connect("clicked", self._on_show_surrounding)
        d_actions.append(self._btn_context)

        self._btn_related = Gtk.Button(label="Search Related Errors")
        self._btn_related.connect("clicked", self._on_search_related)
        d_actions.append(self._btn_related)

        self._btn_svc_status = Gtk.Button(label="Inspect Service Status")
        self._btn_svc_status.connect("clicked", self._on_inspect_selected_service)
        d_actions.append(self._btn_svc_status)

        self._btn_copy = Gtk.Button(label="Copy Entry")
        self._btn_copy.connect("clicked", self._on_copy_selected)
        d_actions.append(self._btn_copy)

        detail_box.append(d_actions)

        detail_scroll = Gtk.ScrolledWindow()
        detail_scroll.set_vexpand(True)
        self._detail_view = Gtk.TextView()
        self._detail_view.set_editable(False)
        self._detail_view.set_monospace(True)
        self._detail_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._detail_buf = self._detail_view.get_buffer()
        self._detail_buf.set_text("Select any log entry above to inspect full journal fields, surrounding log entries, or systemd service status.")
        detail_scroll.set_child(self._detail_view)
        detail_box.append(detail_scroll)

        paned.set_end_child(detail_box)
        outer.append(paned)
        return outer

    def _saved_search_labels(self) -> list[str]:
        return ["(Choose saved search…)"] + [s.get("name", "Untitled") for s in self._saved_searches]

    def _refresh_saved_dropdown(self):
        self._saved_dd.set_model(Gtk.StringList.new(self._saved_search_labels()))
        self._saved_dd.set_selected(0)

    def _on_saved_search_selected(self, dd, _pspec):
        idx = dd.get_selected()
        if idx <= 0 or idx - 1 >= len(self._saved_searches):
            return
        s = self._saved_searches[idx - 1]
        self._query_entry.set_text(s.get("query", ""))
        self._unit_entry.set_text(s.get("unit", ""))
        self._proc_entry.set_text(s.get("process", ""))
        self._case_check.set_active(bool(s.get("case_sensitive", False)))
        self._regex_check.set_active(bool(s.get("use_regex", False)))
        self._user_journal_check.set_active(bool(s.get("user_only", False)))
        self._time_dd.set_selected(max(0, min(len(TIME_RANGES) - 1, int(s.get("time_idx", 1)))))
        self._sev_dd.set_selected(max(0, min(len(SEVERITY_FILTERS) - 1, int(s.get("sev_idx", 0)))))
        self._run_log_search()

    def _on_save_search(self, _btn):
        dlg = Adw.AlertDialog(
            heading="Save Current Search",
            body="Enter a name to save the current filter settings for quick reuse.",
        )
        entry = Gtk.Entry()
        default_name = self._query_entry.get_text().strip() or self._unit_entry.get_text().strip() or "My Log Filter"
        entry.set_text(default_name)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("save", "Save")
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def _done(_d, resp):
            if resp != "save":
                return
            name = entry.get_text().strip()
            if not name:
                return
            rec = {
                "name": name,
                "query": self._query_entry.get_text(),
                "unit": self._unit_entry.get_text(),
                "process": self._proc_entry.get_text(),
                "case_sensitive": self._case_check.get_active(),
                "use_regex": self._regex_check.get_active(),
                "user_only": self._user_journal_check.get_active(),
                "time_idx": self._time_dd.get_selected(),
                "sev_idx": self._sev_dd.get_selected(),
            }
            self._saved_searches = [x for x in self._saved_searches if x.get("name") != name]
            self._saved_searches.append(rec)
            save_saved_searches(self._saved_searches)
            self._refresh_saved_dropdown()
            self._set_status(f"Saved search '{name}'.")

        dlg.connect("response", _done)
        dlg.present(self)

    def _on_delete_saved_search(self, _btn):
        idx = self._saved_dd.get_selected()
        if idx <= 0 or idx - 1 >= len(self._saved_searches):
            self._set_status("Select a saved search from the dropdown first to delete it.")
            return
        removed = self._saved_searches.pop(idx - 1)
        save_saved_searches(self._saved_searches)
        self._refresh_saved_dropdown()
        self._set_status(f"Deleted saved search '{removed.get('name', '')}'.")

    def _run_log_search(self):
        self._query_token += 1
        token = self._query_token
        self._spinner.start()
        self._set_status("Querying journalctl…")

        time_idx = self._time_dd.get_selected()
        since = TIME_RANGES[time_idx][1] if 0 <= time_idx < len(TIME_RANGES) else "1 hour ago"
        boot_idx = self._boot_dd.get_selected()
        boot = self._boots[boot_idx][1] if 0 <= boot_idx < len(self._boots) else "0"
        sev_idx = self._sev_dd.get_selected()
        max_prio = SEVERITY_FILTERS[sev_idx][1] if 0 <= sev_idx < len(SEVERITY_FILTERS) else "7"

        params = {
            "query": self._query_entry.get_text(),
            "case_sensitive": self._case_check.get_active(),
            "use_regex": self._regex_check.get_active(),
            "since": since,
            "boot": boot,
            "unit": self._unit_entry.get_text(),
            "process": self._proc_entry.get_text(),
            "max_priority": max_prio,
            "user_only": self._user_journal_check.get_active(),
        }

        def _worker():
            entries, err = query_journal(**params)
            GLib.idle_add(self._on_log_search_done, token, entries, err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_log_search_done(self, token: int, entries: list[dict], err: str):
        if token != self._query_token:
            return False
        self._spinner.stop()
        if err:
            self._set_status(f"Journal error: {err}")
        else:
            self._entries = entries
            self._rebuild_log_model()
        return False

    def _rebuild_log_model(self):
        while True:
            row = self._log_listbox.get_row_at_index(0)
            if row is None:
                break
            self._log_listbox.remove(row)

        self._display_entries = apply_dedup_grouping(
            self._entries,
            self._group_check.get_active(),
            self._dedup_check.get_active(),
        )

        # Render newest first for immediate visibility
        shown = list(reversed(self._display_entries))[:500]
        err_cnt = sum(1 for e in self._display_entries if e["priority"] <= 3)
        warn_cnt = sum(1 for e in self._display_entries if e["priority"] == 4)

        for entry in shown:
            row = Gtk.ListBoxRow()
            row._jos_entry = entry
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.set_margin_start(6)
            box.set_margin_end(6)
            box.set_margin_top(3)
            box.set_margin_bottom(3)

            ts_lbl = Gtk.Label(label=entry["timestamp"], xalign=0)
            ts_lbl.set_size_request(160, -1)
            ts_lbl.add_css_class("monospace")
            box.append(ts_lbl)

            sev_text = entry["severity"]
            if entry.get("count", 1) > 1:
                sev_text = f"{sev_text} ×{entry['count']}"
            sev_lbl = Gtk.Label(label=sev_text, xalign=0)
            sev_lbl.set_size_request(72, -1)
            if entry["severity_tag"] == "err":
                sev_lbl.add_css_class("error")
            elif entry["severity_tag"] == "warn":
                sev_lbl.add_css_class("warning")
            else:
                sev_lbl.add_css_class("dim-label")
            box.append(sev_lbl)

            unit_lbl = Gtk.Label(label=entry["unit"][:28], xalign=0)
            unit_lbl.set_size_request(190, -1)
            unit_lbl.set_ellipsize(3)
            box.append(unit_lbl)

            proc_txt = f"{entry['process']} ({entry['pid']})" if entry["pid"] else entry["process"]
            proc_lbl = Gtk.Label(label=proc_txt[:22], xalign=0)
            proc_lbl.set_size_request(145, -1)
            proc_lbl.set_ellipsize(3)
            box.append(proc_lbl)

            msg_one = entry["message"].replace("\n", " ")
            msg_lbl = Gtk.Label(label=msg_one[:220], xalign=0)
            msg_lbl.set_hexpand(True)
            msg_lbl.set_ellipsize(3)
            if entry["severity_tag"] == "err":
                msg_lbl.add_css_class("error")
            elif entry["severity_tag"] == "warn":
                msg_lbl.add_css_class("warning")
            box.append(msg_lbl)

            row.set_child(box)

            # Right-click context menu on each row
            gesture = Gtk.GestureClick.new()
            gesture.set_button(3)
            gesture.connect("pressed", self._on_row_right_click, row, entry)
            row.add_controller(gesture)

            self._log_listbox.append(row)

        self._count_lbl.set_text(
            f"{len(self._display_entries)} shown ({err_cnt} errors, {warn_cnt} warnings)"
        )
        self._set_status(
            f"Loaded {len(self._entries)} matching journal entries ({err_cnt} errors, {warn_cnt} warnings)."
        )

    def _on_row_right_click(self, _gesture, _n_press, x, y, row, entry):
        self._log_listbox.select_row(row)
        self._selected_entry = entry

        pop = Gtk.Popover()
        pop.set_parent(row)
        rect = Gdk.Rectangle()
        rect.x = int(x)
        rect.y = int(y)
        rect.width = 1
        rect.height = 1
        pop.set_pointing_to(rect)

        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        menu_box.set_margin_start(6)
        menu_box.set_margin_end(6)
        menu_box.set_margin_top(6)
        menu_box.set_margin_bottom(6)

        for label, cb in [
            ("Expand Full Log Details", lambda: self._show_entry_details(entry)),
            ("Show Surrounding Log Entries", lambda: self._on_show_surrounding(None)),
            ("Search Related Errors", lambda: self._on_search_related(None)),
            ("Inspect Systemd Service Status", lambda: self._on_inspect_selected_service(None)),
            ("Copy Entry to Clipboard", lambda: self._on_copy_selected(None)),
        ]:
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            btn.set_halign(Gtk.Align.FILL)
            btn.connect("clicked", lambda _b, fn=cb, p=pop: (p.popdown(), fn()))
            menu_box.append(btn)

        pop.set_child(menu_box)
        pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
        pop.popup()

    def _on_log_row_selected(self, _lb, row):
        if row is None:
            return
        entry = getattr(row, "_jos_entry", None)
        if entry:
            self._selected_entry = entry
            self._show_entry_details(entry)

    def _show_entry_details(self, entry: dict):
        raw = entry.get("raw", {})
        lines = [
            f"Timestamp : {entry['timestamp']}",
            f"Severity  : {entry['severity']} (priority {entry['priority']})",
            f"Unit      : {entry['unit']}",
            f"Process   : {entry['process']}   PID: {entry['pid'] or 'N/A'}",
            f"Repeats   : {entry.get('count', 1)}",
            f"Boot ID   : {entry.get('boot_id', '')}",
            "-" * 72,
            "MESSAGE:",
            entry["message"],
            "-" * 72,
            "JOURNAL METADATA:",
        ]
        for k in sorted(raw.keys()):
            if k in ("MESSAGE", "__CURSOR"):
                continue
            v = raw[k]
            if isinstance(v, list):
                v = f"<{len(v)} bytes>"
            lines.append(f"  {k} = {v}")
        self._detail_buf.set_text("\n".join(lines))

    def _on_show_surrounding(self, _btn):
        if not self._selected_entry:
            self._set_status("Select a log entry first.")
            return
        entry = self._selected_entry
        user_only = self._user_journal_check.get_active()
        self._spinner.start()
        self._set_status("Fetching surrounding log entries…")

        def _worker():
            ctx = fetch_surrounding_entries(entry, radius=10, user_only=user_only)
            GLib.idle_add(self._show_surrounding_result, entry, ctx)

        threading.Thread(target=_worker, daemon=True).start()

    def _show_surrounding_result(self, target: dict, ctx: list[dict]):
        self._spinner.stop()
        if not ctx:
            self._detail_buf.set_text("No surrounding entries could be retrieved for this record.")
            return False
        lines = [f"=== Surrounding Log Entries around {target['timestamp']} ({len(ctx)} lines) ===", ""]
        for item in ctx:
            marker = ">>> " if item.get("cursor") == target.get("cursor") else "    "
            lines.append(
                f"{marker}{item['timestamp']} [{item['severity']:6s}] {item['unit']} ({item['process']}[{item['pid']}]) : {item['message']}"
            )
        self._detail_buf.set_text("\n".join(lines))
        self._set_status(f"Loaded {len(ctx)} surrounding log entries.")
        return False

    def _on_search_related(self, _btn):
        if not self._selected_entry:
            self._set_status("Select a log entry first.")
            return
        e = self._selected_entry
        if e["unit"] and e["unit"] != "-":
            self._unit_entry.set_text(e["unit"])
            self._proc_entry.set_text("")
        else:
            self._proc_entry.set_text(e["process"])
        self._query_entry.set_text("")
        self._sev_dd.set_selected(3)  # Warning & higher
        self._run_log_search()

    def _on_inspect_selected_service(self, _btn):
        if not self._selected_entry:
            self._set_status("Select a log entry first.")
            return
        unit = self._selected_entry["unit"]
        self._spinner.start()
        self._set_status(f"Inspecting systemd status for {unit}…")

        def _worker():
            txt = inspect_systemd_unit(unit)
            GLib.idle_add(self._show_text_in_detail, txt, f"Inspected service status for {unit}.")

        threading.Thread(target=_worker, daemon=True).start()

    def _show_text_in_detail(self, text: str, status: str):
        self._spinner.stop()
        self._detail_buf.set_text(text)
        self._set_status(status)
        return False

    def _on_copy_selected(self, _btn):
        if not self._selected_entry:
            self._set_status("Select a log entry first.")
            return
        e = self._selected_entry
        text = f"{e['timestamp']} [{e['severity']}] {e['unit']} ({e['process']}[{e['pid']}]) {e['message']}"
        clip = Gdk.Display.get_default().get_clipboard()
        clip.set(text)
        self._set_status("Copied selected log entry to clipboard.")

    # ------------------------------------------------------------------
    # TAB 2: INTERACTIVE GUIDED DIAGNOSTICS (7-Step Workflow)
    # ------------------------------------------------------------------
    def _build_guided_tab(self) -> Gtk.Widget:
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_margin_start(12)
        paned.set_margin_end(12)
        paned.set_margin_top(6)
        paned.set_margin_bottom(6)
        paned.set_position(320)

        # Left panel: Step 1 — Select Problem Category + Time Window + Run
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        step1_lbl = Gtk.Label(label="1. Select a Problem Category", xalign=0)
        step1_lbl.add_css_class("heading")
        left.append(step1_lbl)

        hint = Gtk.Label(
            label="Guided diagnostics inspects real logs, separates confirmed errors from possible causes, and offers safe read-only verification commands.",
            xalign=0,
        )
        hint.set_wrap(True)
        hint.add_css_class("caption")
        hint.add_css_class("dim-label")
        left.append(hint)

        self._diag_time_dd = Gtk.DropDown.new_from_strings([t[0] for t in TIME_RANGES])
        self._diag_time_dd.set_selected(3)  # Last 24 hours
        left.append(self._diag_time_dd)

        cat_scroll = Gtk.ScrolledWindow()
        cat_scroll.set_vexpand(True)
        self._cat_listbox = Gtk.ListBox()
        self._cat_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        for cat in DIAGNOSTIC_CATEGORIES:
            row = Gtk.ListBoxRow()
            row._jos_cat = cat
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            b.set_margin_start(8)
            b.set_margin_end(8)
            b.set_margin_top(6)
            b.set_margin_bottom(6)
            t = Gtk.Label(label=cat["title"], xalign=0)
            t.add_css_class("heading")
            d = Gtk.Label(label=cat["summary"], xalign=0)
            d.set_wrap(True)
            d.add_css_class("caption")
            d.add_css_class("dim-label")
            b.append(t)
            b.append(d)
            row.set_child(b)
            self._cat_listbox.append(row)
        self._cat_listbox.select_row(self._cat_listbox.get_row_at_index(0))
        cat_scroll.set_child(self._cat_listbox)
        left.append(cat_scroll)

        run_btn = Gtk.Button(label="Run Guided Diagnosis")
        run_btn.add_css_class("suggested-action")
        run_btn.connect("clicked", self._on_run_guided_diagnosis)
        left.append(run_btn)

        paned.set_start_child(left)

        # Right panel: Steps 2-7 structured results + Read-only diagnostic actions
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_margin_start(10)

        self._diag_summary_lbl = Gtk.Label(
            label="Choose a category on the left and click 'Run Guided Diagnosis'.",
            xalign=0,
        )
        self._diag_summary_lbl.set_wrap(True)
        self._diag_summary_lbl.add_css_class("heading")
        right.append(self._diag_summary_lbl)

        safety_note = Gtk.Label(
            label="Safety guarantee: J_OS System Debugger never automatically executes destructive repair commands. All quick actions below are strictly read-only inspection probes.",
            xalign=0,
        )
        safety_note.set_wrap(True)
        safety_note.add_css_class("caption")
        safety_note.add_css_class("dim-label")
        right.append(safety_note)

        # Read-only action buttons bar
        self._diag_actions_box = Gtk.FlowBox()
        self._diag_actions_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._diag_actions_box.set_max_children_per_line(4)
        self._diag_actions_box.set_row_spacing(6)
        self._diag_actions_box.set_column_spacing(6)
        right.append(self._diag_actions_box)

        # Report + Action Output split
        r_paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        r_paned.set_vexpand(True)
        r_paned.set_position(360)

        rep_scroll = Gtk.ScrolledWindow()
        rep_scroll.set_vexpand(True)
        self._diag_report_view = Gtk.TextView()
        self._diag_report_view.set_editable(False)
        self._diag_report_view.set_monospace(True)
        self._diag_report_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._diag_report_buf = self._diag_report_view.get_buffer()
        self._diag_report_buf.set_text("No diagnostic run yet.")
        rep_scroll.set_child(self._diag_report_view)
        r_paned.set_start_child(rep_scroll)

        act_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        act_hdr = Gtk.Label(label="Step 7 — Read-Only Diagnostic Action Output", xalign=0)
        act_hdr.add_css_class("heading")
        act_box.append(act_hdr)
        act_scroll = Gtk.ScrolledWindow()
        act_scroll.set_vexpand(True)
        self._diag_action_view = Gtk.TextView()
        self._diag_action_view.set_editable(False)
        self._diag_action_view.set_monospace(True)
        self._diag_action_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._diag_action_buf = self._diag_action_view.get_buffer()
        self._diag_action_buf.set_text("Click any read-only diagnostic action button above to inspect live system state here.")
        act_scroll.set_child(self._diag_action_view)
        act_box.append(act_scroll)
        r_paned.set_end_child(act_box)

        right.append(r_paned)
        paned.set_end_child(right)
        return paned

    def _on_run_guided_diagnosis(self, _btn):
        row = self._cat_listbox.get_selected_row()
        if row is None:
            return
        cat = row._jos_cat
        t_idx = self._diag_time_dd.get_selected()
        since = TIME_RANGES[t_idx][1] if 0 <= t_idx < len(TIME_RANGES) else "24 hours ago"

        self._spinner.start()
        self._diag_summary_lbl.set_text(f"Analyzing '{cat['title']}' logs ({TIME_RANGES[t_idx][0]})…")
        self._set_status(f"Running guided diagnostics for {cat['title']}…")

        def _worker():
            res = run_guided_diagnostic(cat, since=since, boot="0")
            GLib.idle_add(self._on_guided_diagnosis_done, res)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_guided_diagnosis_done(self, res: dict):
        self._spinner.stop()
        self._last_diag_result = res
        cat = res["category"]
        confirmed = res["confirmed_errors"]
        warns = res["warnings"]
        causes = res["possible_causes"]

        self._diag_summary_lbl.set_text(
            f"{cat['title']}: {len(confirmed)} confirmed error(s), {len(warns)} warning(s), {len(causes)} possible cause pattern(s)."
        )

        # Populate read-only action buttons
        while True:
            child = self._diag_actions_box.get_child_at_index(0)
            if child is None:
                break
            self._diag_actions_box.remove(child)

        for label, cmd in cat.get("actions", []):
            btn = Gtk.Button(label=f"Run Read-Only: {label}")
            btn.connect("clicked", lambda _b, c=cmd, l=label: self._run_readonly_action(l, c))
            self._diag_actions_box.append(btn)

        # Format structured report clearly distinguishing confirmed errors vs hypotheses
        lines = [
            f"=== GUIDED DIAGNOSTIC REPORT: {cat['title']} ===",
            f"Generated : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Scope     : {'User session journal (--user)' if cat.get('user_journal') else 'System journal'}",
            "",
            f"[CONFIRMED ERRORS IN JOURNAL] ({len(confirmed)} recorded at priority ERR/CRIT/ALERT/EMERG)",
        ]
        if res["error"]:
            lines.append(f"  ! Query error: {res['error']}")
        if not confirmed:
            lines.append("  None found in the selected time window.")
        else:
            for e in confirmed[-20:]:
                lines.append(f"  • {e['timestamp']} [{e['severity']}] {e['unit']} ({e['process']}[{e['pid']}]): {e['message']}")

        lines.extend([
            "",
            f"[WARNINGS IN JOURNAL] ({len(warns)} recorded at priority WARN)",
        ])
        if not warns:
            lines.append("  None found in the selected time window.")
        else:
            for e in warns[-12:]:
                lines.append(f"  • {e['timestamp']} [{e['severity']}] {e['unit']} ({e['process']}): {e['message']}")

        lines.extend([
            "",
            "[POSSIBLE CAUSES & EXPLANATIONS — HYPOTHESES, NOT AUTOMATICALLY PROVEN]",
        ])
        if not causes:
            lines.append("  No known error-signature rules matched. Inspect the raw events above or run the read-only probes.")
        else:
            for i, c in enumerate(causes, 1):
                s = c["sample"]
                lines.append(f"  {i}. Possible Cause: {c['hypothesis']} (matched {c['match_count']} event(s))")
                lines.append(f"     Supporting Evidence: {s['timestamp']} {s['unit']}: {s['message'][:180]}")
                lines.append(f"     Suggested Next Step: {c['suggestion']}")

        self._diag_report_buf.set_text("\n".join(lines))
        self._set_status(f"Guided diagnosis complete for {cat['title']}.")
        return False

    def _run_readonly_action(self, label: str, cmd: list[str]):
        self._spinner.start()
        self._set_status(f"Running read-only check: {label}…")

        def _worker():
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                out = (cp.stdout or "") + (("\n--- stderr ---\n" + cp.stderr) if cp.stderr else "")
                header = f"$ {shlex.join(cmd)}   (exit={cp.returncode})\n" + ("=" * 72) + "\n"
                text = header + (out.strip() or "(no output)")
            except FileNotFoundError:
                text = f"Command '{cmd[0]}' is not installed on this system."
            except Exception as exc:
                text = f"Failed to run '{label}': {exc}"
            GLib.idle_add(self._on_readonly_action_done, label, text)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_readonly_action_done(self, label: str, text: str):
        self._spinner.stop()
        self._diag_action_buf.set_text(text)
        self._set_status(f"Completed read-only check: {label}.")
        return False

    # ------------------------------------------------------------------
    # TAB 3: SERVICE INSPECTOR
    # ------------------------------------------------------------------
    def _build_services_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._svc_filter = Gtk.SearchEntry()
        self._svc_filter.set_hexpand(True)
        self._svc_filter.set_placeholder_text("Filter systemd services by name or state (e.g. failed, NetworkManager)…")
        self._svc_filter.connect("search-changed", lambda _e: self._render_services())
        bar.append(self._svc_filter)

        self._svc_user_check = Gtk.CheckButton(label="User services (--user)")
        self._svc_user_check.connect("toggled", lambda _c: self._refresh_services())
        bar.append(self._svc_user_check)

        ref = Gtk.Button(label="Reload Units")
        ref.connect("clicked", lambda _b: self._refresh_services())
        bar.append(ref)
        box.append(bar)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_vexpand(True)
        paned.set_position(460)

        left_scroll = Gtk.ScrolledWindow()
        left_scroll.set_vexpand(True)
        self._svc_listbox = Gtk.ListBox()
        self._svc_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._svc_listbox.connect("row-selected", self._on_service_selected)
        left_scroll.set_child(self._svc_listbox)
        paned.set_start_child(left_scroll)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right.set_margin_start(8)
        r_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._svc_hdr = Gtk.Label(label="Select a service to inspect its status", xalign=0)
        self._svc_hdr.add_css_class("heading")
        self._svc_hdr.set_hexpand(True)
        r_bar.append(self._svc_hdr)

        open_logs_btn = Gtk.Button(label="View Unit Logs in Log Search")
        open_logs_btn.connect("clicked", self._on_open_unit_logs)
        r_bar.append(open_logs_btn)
        right.append(r_bar)

        r_scroll = Gtk.ScrolledWindow()
        r_scroll.set_vexpand(True)
        self._svc_status_view = Gtk.TextView()
        self._svc_status_view.set_editable(False)
        self._svc_status_view.set_monospace(True)
        self._svc_status_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._svc_status_buf = self._svc_status_view.get_buffer()
        r_scroll.set_child(self._svc_status_view)
        right.append(r_scroll)

        paned.set_end_child(right)
        box.append(paned)

        self._all_services: list[dict] = []
        self._selected_service: dict | None = None
        self._svc_list_seq = 0
        self._svc_status_seq = 0
        return box

    def _refresh_services(self):
        self._svc_list_seq += 1
        seq = self._svc_list_seq
        user_scope = self._svc_user_check.get_active()
        self._spinner.start()

        def _worker():
            rows = list_systemd_units(user_scope=user_scope)
            GLib.idle_add(self._on_services_loaded, seq, rows)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_services_loaded(self, seq: int, rows: list[dict]):
        if seq != self._svc_list_seq:
            return False
        self._spinner.stop()
        self._all_services = rows
        self._render_services()
        return False

    def _render_services(self):
        while True:
            r = self._svc_listbox.get_row_at_index(0)
            if r is None:
                break
            self._svc_listbox.remove(r)

        flt = self._svc_filter.get_text().strip().lower()
        for svc in self._all_services:
            if flt and flt not in f"{svc['unit']} {svc['active']} {svc['sub']} {svc['description']}".lower():
                continue
            row = Gtk.ListBoxRow()
            row._jos_svc = svc
            hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hb.set_margin_start(6)
            hb.set_margin_end(6)
            hb.set_margin_top(4)
            hb.set_margin_bottom(4)

            st = Gtk.Label(label=f"{svc['active']}/{svc['sub']}", xalign=0)
            st.set_size_request(115, -1)
            if svc["active"] == "failed":
                st.add_css_class("error")
            elif svc["active"] == "active":
                st.add_css_class("success")
            else:
                st.add_css_class("dim-label")
            hb.append(st)

            vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            vb.set_hexpand(True)
            nm = Gtk.Label(label=svc["unit"], xalign=0)
            nm.set_ellipsize(3)
            ds = Gtk.Label(label=svc["description"], xalign=0)
            ds.add_css_class("caption")
            ds.add_css_class("dim-label")
            ds.set_ellipsize(3)
            vb.append(nm)
            vb.append(ds)
            hb.append(vb)

            row.set_child(hb)
            self._svc_listbox.append(row)

    def _on_service_selected(self, _lb, row):
        if row is None:
            return
        svc = getattr(row, "_jos_svc", None)
        if not svc:
            return
        self._selected_service = svc
        self._svc_status_seq += 1
        seq = self._svc_status_seq
        self._svc_hdr.set_text(f"{svc['unit']} ({svc['scope']} · {svc['active']}/{svc['sub']})")
        self._spinner.start()

        def _worker():
            cmd = ["systemctl"]
            if svc["scope"] == "user":
                cmd.append("--user")
            cmd.extend(["status", "--no-pager", "--full", svc["unit"]])
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
                txt = (cp.stdout or "") + (("\n" + cp.stderr) if cp.stderr else "")
            except Exception as exc:
                txt = str(exc)
            GLib.idle_add(self._on_service_status_ready, seq, txt)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_service_status_ready(self, seq: int, txt: str):
        if seq != self._svc_status_seq:
            return False
        self._spinner.stop()
        self._svc_status_buf.set_text(txt.strip() or "(empty)")
        return False

    def _on_open_unit_logs(self, _btn):
        if not self._selected_service:
            return
        self._unit_entry.set_text(self._selected_service["unit"])
        self._user_journal_check.set_active(self._selected_service["scope"] == "user")
        self._stack.set_visible_child_name("search")
        self._run_log_search()

    # ------------------------------------------------------------------
    # EXPORT DIAGNOSTIC REPORT
    # ------------------------------------------------------------------
    def _on_export_report(self, _btn):
        dlg = Gtk.FileDialog()
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        dlg.set_initial_name(f"jos-diagnostic-report-{ts}.md")

        def _done(d, res):
            try:
                gfile = d.save_finish(res)
                if not gfile:
                    return
                path = Path(gfile.get_path())
                report = self._build_export_markdown()
                path.write_text(report, encoding="utf-8")
                self._set_status(f"Exported diagnostic report to {path}")
            except Exception as exc:
                if "dismissed" not in str(exc).lower():
                    self._set_status(f"Export failed: {exc}")

        dlg.save(self, None, _done)

    def _build_export_markdown(self) -> str:
        lines = [
            "# J_OS System Debugger Diagnostic Report",
            f"- Generated: {datetime.datetime.now().isoformat(timespec='seconds')}",
            f"- Host: {os.uname().nodename} ({os.uname().sysname} {os.uname().release})",
            "",
        ]
        if self._last_diag_result:
            start_it = self._diag_report_buf.get_start_iter()
            end_it = self._diag_report_buf.get_end_iter()
            lines.extend([
                "## Guided Diagnostic Summary",
                "```",
                self._diag_report_buf.get_text(start_it, end_it, False),
                "```",
                "",
            ])
        lines.append(f"## Log Search Results ({len(self._display_entries)} entries)")
        lines.append("```")
        for e in self._display_entries[-200:]:
            cnt = f" (x{e['count']})" if e.get("count", 1) > 1 else ""
            lines.append(f"{e['timestamp']} [{e['severity']}]{cnt} {e['unit']} ({e['process']}[{e['pid']}]): {e['message']}")
        lines.append("```")
        return "\n".join(lines) + "\n"

    def _set_status(self, msg: str):
        self._status_label.set_text(msg)


class SystemDebuggerApp(Adw.Application):
    def __init__(self, initial_tab: str = "search"):
        super().__init__(
            application_id="org.jos.SystemDebugger",
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._initial_tab = "guided" if initial_tab == "diagnostics" else initial_tab
        self._win = None

    def do_command_line(self, command_line):
        args = command_line.get_arguments()[1:]
        tab = None
        for i, a in enumerate(args):
            if a == "--tab" and i + 1 < len(args):
                tab = args[i + 1]
            elif a.startswith("--tab="):
                tab = a.split("=", 1)[1]
        if tab:
            norm = "guided" if tab == "diagnostics" else tab
            if norm in ("search", "guided", "services"):
                self._initial_tab = norm
        self.activate()
        if self._win is not None and self._initial_tab in ("search", "guided", "services"):
            self._win._stack.set_visible_child_name(self._initial_tab)
        return 0

    def do_activate(self):
        if jos_theme is not None and not getattr(self, "_theme_provider", None):
            self._jos_settings = jos_theme.load_jos_settings()
            self._theme_provider = jos_theme.install_live_theme(self._jos_settings)
        if self._win is None:
            self._win = SystemDebuggerWindow(self, initial_tab=self._initial_tab)
        self._win.present()


def main():
    parser = argparse.ArgumentParser(description="J_OS System Debugger")
    parser.add_argument("--tab", default="search", choices=["search", "guided", "diagnostics", "services"])
    args, _unknown = parser.parse_known_args()
    app = SystemDebuggerApp(initial_tab=args.tab)
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
