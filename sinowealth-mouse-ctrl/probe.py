#!/usr/bin/env python3
"""Read-only hardware probe for Sinowealth 258a:1007 Gaming Mouse.

Queries firmware version, active profile, onboard profile configs, button tables,
debounce time, and LOD/angle-snapping without modifying any onboard memory.
Saves a raw JSON snapshot for safe factory backup.
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import sys
import time
from pathlib import Path

VID = 0x258A
PID = 0x1007

SENSOR_NAMES = {
    0x02: "A3050 (Avago)",
    0x06: "PMW3360",
    0x08: "PMW3212",
    0x0B: "PAW3325",
    0x0E: "PMW3327",
    0x0F: "PMW3389",
}

RGB_EFFECTS = {
    0x00: "Off",
    0x01: "Glorious / Rainbow Stream",
    0x02: "Single Steady Color",
    0x03: "7-Color Breathing",
    0x04: "Tail / Neon Tail",
    0x05: "Full RGB Breathing / Neon",
    0x06: "Multi-Zone Constant Color",
    0x07: "Rave / Flicker",
    0x08: "Random / Streaming",
    0x09: "Wave",
    0x0A: "Single-Color Breathing",
    0xFF: "Not Supported",
}

REPORT_RATES = {1: 125, 2: 250, 3: 500, 4: 1000}


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ioc_type << 8) | nr


def hidiocsfeature(length: int) -> int:
    return _ioc(3, ord("H"), 0x06, length)


def hidiocgfeature(length: int) -> int:
    return _ioc(3, ord("H"), 0x07, length)


def parse_report_sizes(desc: bytes) -> dict[int, int]:
    """Extract feature report lengths (including report ID byte) from HID descriptor."""
    sizes: dict[int, int] = {}
    report_id = None
    report_size = 0
    report_count = 0
    i = 0
    while i < len(desc):
        b = desc[i]
        i += 1
        if b == 0xFE:  # Long item
            if i + 1 >= len(desc):
                break
            data_len = desc[i]
            i += 2 + data_len
            continue
        size_code = b & 0x03
        data_len = 4 if size_code == 3 else size_code
        tag = b & 0xFC
        data = desc[i : i + data_len]
        i += data_len
        val = int.from_bytes(data, "little") if data else 0
        if tag == 0x84:  # Report ID
            report_id = val
        elif tag == 0x74:  # Report Size
            report_size = val
        elif tag == 0x94:  # Report Count
            report_count = val
        elif tag == 0xB0 and report_id is not None:  # Feature
            byte_len = (report_size * report_count + 7) // 8 + 1
            sizes[report_id] = sizes.get(report_id, 0) + byte_len
    return sizes


def find_vendor_hidraw() -> tuple[str, dict[int, int]]:
    for sys_path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uevent_path = Path(sys_path) / "device" / "uevent"
        if not uevent_path.exists():
            continue
        uevent = uevent_path.read_text(errors="ignore")
        if f"{VID:04X}" not in uevent.upper() or f"{PID:04X}" not in uevent.upper():
            continue
        desc_path = Path(sys_path) / "device" / "report_descriptor"
        desc = desc_path.read_bytes()
        sizes = parse_report_sizes(desc)
        if 0x05 in sizes and (0x04 in sizes or 0x06 in sizes):
            dev_node = f"/dev/{Path(sys_path).name}"
            return dev_node, sizes
    raise FileNotFoundError("Could not find Sinowealth 258a:1007 vendor hidraw interface.")


def set_feature(fd: int, data: bytes) -> int:
    buf = bytearray(data)
    return fcntl.ioctl(fd, hidiocsfeature(len(buf)), buf, True)


def get_feature(fd: int, report_id: int, length: int) -> bytes:
    buf = bytearray(length)
    buf[0] = report_id
    rc = fcntl.ioctl(fd, hidiocgfeature(length), buf, True)
    return bytes(buf[:rc]) if rc > 0 else bytes(buf)


def cmd_read(fd: int, cmd: int, cmd_len: int = 6) -> bytes:
    req = bytearray(cmd_len)
    req[0] = 0x05
    req[1] = cmd
    set_feature(fd, req)
    time.sleep(0.02)
    return get_feature(fd, 0x05, cmd_len)


def config_read(fd: int, cmd: int, report_id: int, report_len: int, cmd_len: int = 6) -> bytes:
    req = bytearray(cmd_len)
    req[0] = 0x05
    req[1] = cmd
    set_feature(fd, req)
    time.sleep(0.03)
    return get_feature(fd, report_id, report_len)


def decode_button(b: bytes) -> str:
    t, d0, d1, d2 = b[0], b[1], b[2], b[3]
    if t == 0x00:
        return "None (0x00)"
    if t == 0x11:
        names = {0x01: "Left", 0x02: "Right", 0x04: "Middle", 0x08: "Forward (Btn5)", 0x10: "Back (Btn4)"}
        return f"MouseButton({names.get(d0, hex(d0))})"
    if t == 0x12:
        return f"Wheel({'Up' if d0 == 1 else 'Down' if d0 == 0xFF else hex(d0)})"
    if t == 0x21:
        return f"Key(mod={d0:#04x}, usage={d1:#04x})"
    if t == 0x22:
        return f"Media({d0:#04x}, {d1:#04x}, {d2:#04x})"
    if t == 0x31:
        return f"RapidFire(btn={d0:#04x}, delay={d1}, count={d2})"
    if t == 0x41:
        sub = {0: "DPI Cycle", 1: "DPI Up", 2: "DPI Down"}.get(d0, hex(d0))
        return f"SwitchDPI({sub})"
    if t == 0x42:
        return f"DPILock({d0 * 100} DPI)"
    if t == 0x50:
        sub = {1: "Disabled", 4: "Cycle Polling Rate", 6: "Cycle Profile", 7: "Cycle LED Mode"}.get(d0, hex(d0))
        return f"Special({sub})"
    if t == 0x70:
        return f"Macro(idx={d0}, mode={d1:#04x}, opt={d2})"
    return f"Unknown({b.hex(' ')})"


def main() -> int:
    dev_node, sizes = find_vendor_hidraw()
    print(f"Found Sinowealth vendor interface: {dev_node}")
    print(f"Feature report sizes (including report ID): { {hex(k): v for k, v in sizes.items()} }")

    try:
        fd = os.open(dev_node, os.O_RDWR)
    except PermissionError:
        print(f"\nPermission denied opening {dev_node}.")
        print("Run: sudo /home/jrrosenbum/J_OS/sinowealth-mouse-ctrl/install-udev.sh")
        return 1

    snapshot: dict[str, object] = {
        "device": dev_node,
        "report_sizes": {hex(k): v for k, v in sizes.items()},
    }

    try:
        cmd_len = sizes.get(0x05, 6)
        cfg_rid = 0x04 if 0x04 in sizes else 0x06
        cfg_len = sizes[cfg_rid]

        # 1. Firmware version
        fw_raw = cmd_read(fd, 0x01, cmd_len)
        fw_str = fw_raw[2:6].decode("ascii", errors="replace")
        print(f"\n[FW 0x01] raw={fw_raw.hex(' ')}  version='{fw_str}'")
        snapshot["fw_raw"] = fw_raw.hex()
        snapshot["fw_version"] = fw_str

        # 2. Active profile
        try:
            prof_raw = cmd_read(fd, 0x02, cmd_len)
            print(f"[Profile 0x02] raw={prof_raw.hex(' ')}  active_profile={prof_raw[2]}")
            snapshot["active_profile_raw"] = prof_raw.hex()
        except OSError as e:
            print(f"[Profile 0x02] FAILED: {e}")

        # 3. Debounce
        try:
            deb_raw = cmd_read(fd, 0x1A, cmd_len)
            print(f"[Debounce 0x1A] raw={deb_raw.hex(' ')}  debounce={deb_raw[2] * 2} ms")
            snapshot["debounce_raw"] = deb_raw.hex()
        except OSError as e:
            print(f"[Debounce 0x1A] FAILED/UNSUPPORTED: {e}")

        # 4. LOD & Angle Snapping (0x1B)
        try:
            lod_raw = cmd_read(fd, 0x1B, cmd_len)
            print(f"[LOD/AngleSnap 0x1B] raw={lod_raw.hex(' ')}")
            snapshot["lod_1b_raw"] = lod_raw.hex()
        except OSError as e:
            print(f"[LOD/AngleSnap 0x1B] FAILED/UNSUPPORTED: {e}")

        # 5. Read profile configs & buttons (profiles 1..3)
        profiles_data = {}
        for p_idx, (c_cmd, b_cmd) in enumerate([(0x11, 0x12), (0x21, 0x22), (0x31, 0x32)], start=1):
            print(f"\n--- Profile {p_idx} (cfg={c_cmd:#04x}, btn={b_cmd:#04x}) ---")
            p_info: dict[str, object] = {}
            try:
                cfg = config_read(fd, c_cmd, cfg_rid, cfg_len, cmd_len)
                p_info["config_len"] = len(cfg)
                p_info["config_hex"] = cfg.hex()
                sensor = cfg[9] if len(cfg) > 9 else 0
                rate_raw = cfg[10] & 0x0F if len(cfg) > 10 else 0
                flags = (cfg[10] >> 4) & 0x0F if len(cfg) > 10 else 0
                dpi_cnt = cfg[11] & 0x0F if len(cfg) > 11 else 0
                active_dpi = (cfg[11] >> 4) & 0x0F if len(cfg) > 11 else 0
                disabled = cfg[12] if len(cfg) > 12 else 0
                rgb_eff = cfg[53] if len(cfg) > 53 else 0xFF
                lod_cfg = cfg[129] if len(cfg) > 129 else None
                print(f"  Config len={len(cfg)}, hdr={cfg[:10].hex(' ')}")
                print(f"  Sensor={sensor:#04x} ({SENSOR_NAMES.get(sensor, 'Unknown')})")
                print(f"  Polling={REPORT_RATES.get(rate_raw, f'raw({rate_raw})')} Hz, flags={flags:#x}")
                print(f"  DPI count={dpi_cnt}, active_slot={active_dpi}, disabled_mask={disabled:#010b}")
                print(f"  DPI raw bytes[13:29]={cfg[13:29].hex(' ')}")
                print(f"  DPI colors[29:53]={cfg[29:53].hex(' ')}")
                print(f"  RGB effect={rgb_eff:#04x} ({RGB_EFFECTS.get(rgb_eff, 'Unknown')})")
                print(f"  RGB bytes[53:135]={cfg[53:min(len(cfg),135)].hex(' ')}")
                if lod_cfg is not None:
                    print(f"  Config byte[129] (LOD)={lod_cfg:#04x}")
                # Check non-zero tail bytes
                nz = [(idx, cfg[idx]) for idx in range(len(cfg)) if cfg[idx] != 0]
                print(f"  Last non-zero byte index: {nz[-1][0] if nz else 'none'}")
            except OSError as e:
                print(f"  Config read FAILED: {e}")
                p_info["config_error"] = str(e)

            try:
                btns = config_read(fd, b_cmd, cfg_rid, cfg_len, cmd_len)
                p_info["buttons_len"] = len(btns)
                p_info["buttons_hex"] = btns.hex()
                print(f"  Buttons len={len(btns)}, hdr={btns[:8].hex(' ')}")
                for b_i in range(20):
                    off = 8 + b_i * 4
                    if off + 4 > len(btns):
                        break
                    chunk = btns[off : off + 4]
                    if chunk != b"\x00\x00\x00\x00" and chunk != b"\x50\x01\x00\x00":
                        print(f"    Slot {b_i:2d}: {chunk.hex(' ')} -> {decode_button(chunk)}")
            except OSError as e:
                print(f"  Buttons read FAILED: {e}")
                p_info["buttons_error"] = str(e)

            profiles_data[f"profile_{p_idx}"] = p_info

        snapshot["profiles"] = profiles_data
        out_path = Path(__file__).resolve().parent / "factory_probe_snapshot.json"
        out_path.write_text(json.dumps(snapshot, indent=2))
        print(f"\nSaved read-only snapshot to: {out_path}")
    finally:
        os.close(fd)

    return 0


if __name__ == "__main__":
    sys.exit(main())
