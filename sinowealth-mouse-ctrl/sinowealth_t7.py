#!/usr/bin/env python3
"""Core HID protocol driver for Sinowealth 258a:1007 (T7 / BY-8801 154B/1152B) Gaming Mouse.

Communicates directly with the mouse's vendor HID interface (/dev/hidraw*)
using standard Linux HIDIOCGFEATURE / HIDIOCSFEATURE ioctls without detaching
the kernel HID driver (so remapped keyboard hotkeys and media keys work seamlessly).
"""

from __future__ import annotations

import copy
import fcntl
import glob
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VID = 0x258A
PID = 0x1007

REPORT_ID_CONFIG = 0x04
REPORT_LEN_CONFIG = 154  # 0x9A

REPORT_ID_BUTTONS_MACROS = 0x06
REPORT_LEN_BUTTONS_MACROS = 1152  # 0x480

POLLING_RATES = [125, 250, 500, 1000]

# Hardware DPI lookup table (indices 1..16)
DPI_VALUES = [
    0,
    500,
    750,
    1000,
    1200,
    1600,
    2000,
    2400,
    3000,
    3200,
    3500,
    4000,
    4500,
    5000,
    5500,
    6000,
    7200,
]

LED_EFFECT_BREATH = 0
LED_EFFECT_NEON = 1
LED_EFFECT_STEADY = 2

LED_EFFECT_NAMES = {
    LED_EFFECT_BREATH: "breath",
    LED_EFFECT_NEON: "neon",
    LED_EFFECT_STEADY: "steady",
}

LED_TRANSITION_NONE = 0
LED_TRANSITION_BLINK = 1
LED_TRANSITION_STEADY = 2

LED_TRANSITION_NAMES = {
    LED_TRANSITION_NONE: "none",
    LED_TRANSITION_BLINK: "blink",
    LED_TRANSITION_STEADY: "steady",
}

# Physical button slot labels (slots 1..10)
BUTTON_SLOT_LABELS = {
    1: "Button 1 — Left Click",
    2: "Button 2 — Right Click",
    3: "Button 3 — Middle Click (Wheel)",
    4: "Button 4 — Side Back",
    5: "Button 5 — Side Forward",
    6: "Button 6 — DPI +",
    7: "Button 7 — DPI −",
    8: "Button 8 — Extra / Fire",
    9: "Button 9 — Extra / Aux",
    10: "Button 10 — Mode / LED Switch",
}

MOUSE_BUTTON_CODES = {
    0xF0: "Left Click",
    0xF1: "Right Click",
    0xF2: "Middle Click",
    0xF3: "Back",
    0xF4: "Forward",
}

MOUSE_BUTTON_ALIASES = {
    "left": 0xF0,
    "right": 0xF1,
    "middle": 0xF2,
    "back": 0xF3,
    "forward": 0xF4,
}

# USB HID Modifier bitmask (used in byte 1 of 0x6x keyboard bindings)
MODIFIER_BITS = [
    (0x01, "Ctrl"),
    (0x02, "Shift"),
    (0x04, "Alt"),
    (0x08, "Super"),
    (0x10, "RCtrl"),
    (0x20, "RShift"),
    (0x40, "RAlt"),
    (0x80, "RSuper"),
]

# Standard USB HID Keyboard Usage Page (0x07) table
HID_KEY_NAMES: dict[int, str] = {
    0x04: "A", 0x05: "B", 0x06: "C", 0x07: "D", 0x08: "E", 0x09: "F",
    0x0A: "G", 0x0B: "H", 0x0C: "I", 0x0D: "J", 0x0E: "K", 0x0F: "L",
    0x10: "M", 0x11: "N", 0x12: "O", 0x13: "P", 0x14: "Q", 0x15: "R",
    0x16: "S", 0x17: "T", 0x18: "U", 0x19: "V", 0x1A: "W", 0x1B: "X",
    0x1C: "Y", 0x1D: "Z",
    0x1E: "1", 0x1F: "2", 0x20: "3", 0x21: "4", 0x22: "5",
    0x23: "6", 0x24: "7", 0x25: "8", 0x26: "9", 0x27: "0",
    0x28: "Enter", 0x29: "Esc", 0x2A: "Backspace", 0x2B: "Tab", 0x2C: "Space",
    0x2D: "-", 0x2E: "=", 0x2F: "[", 0x30: "]", 0x31: "\\",
    0x33: ";", 0x34: "'", 0x35: "`", 0x36: ",", 0x37: ".", 0x38: "/",
    0x39: "CapsLock",
    0x3A: "F1", 0x3B: "F2", 0x3C: "F3", 0x3D: "F4", 0x3E: "F5", 0x3F: "F6",
    0x40: "F7", 0x41: "F8", 0x42: "F9", 0x43: "F10", 0x44: "F11", 0x45: "F12",
    0x46: "PrintScreen", 0x47: "ScrollLock", 0x48: "Pause",
    0x49: "Insert", 0x4A: "Home", 0x4B: "PageUp",
    0x4C: "Delete", 0x4D: "End", 0x4E: "PageDown",
    0x4F: "Right", 0x50: "Left", 0x51: "Down", 0x52: "Up",
    0x53: "NumLock", 0x54: "KP_/", 0x55: "KP_*", 0x56: "KP_-", 0x57: "KP_+",
    0x58: "KP_Enter", 0x59: "KP_1", 0x5A: "KP_2", 0x5B: "KP_3", 0x5C: "KP_4",
    0x5D: "KP_5", 0x5E: "KP_6", 0x5F: "KP_7", 0x60: "KP_8", 0x61: "KP_9",
    0x62: "KP_0", 0x63: "KP_.",
    0x65: "Menu",
    0x7F: "Mute", 0x80: "VolUp", 0x81: "VolDown",
    0xE0: "LCtrl", 0xE1: "LShift", 0xE2: "LAlt", 0xE3: "LSuper",
    0xE4: "RCtrl", 0xE5: "RShift", 0xE6: "RAlt", 0xE7: "RSuper",
}

NAME_TO_HID_KEY: dict[str, int] = {v.lower(): k for k, v in HID_KEY_NAMES.items()}
NAME_TO_HID_KEY.update({
    "return": 0x28,
    "escape": 0x29,
    "del": 0x4C,
    "ins": 0x49,
    "pgup": 0x4B,
    "pgdn": 0x4E,
    "minus": 0x2D,
    "equal": 0x2E,
    "slash": 0x38,
    "backslash": 0x31,
    "comma": 0x36,
    "period": 0x37,
    "semicolon": 0x33,
    "apostrophe": 0x34,
    "grave": 0x35,
    "bracketleft": 0x2F,
    "bracketright": 0x30,
    "win": 0xE3,
    "meta": 0xE3,
})

# Macro codes include keyboard HID usages plus 0xF0..0xF4 mouse clicks
MACRO_CODE_NAMES: dict[int, str] = {
    **HID_KEY_NAMES,
    0xF0: "Mouse Left",
    0xF1: "Mouse Right",
    0xF2: "Mouse Middle",
    0xF3: "Mouse Back",
    0xF4: "Mouse Forward",
}

CONFIG_DIR = Path.home() / ".config" / "sinowealth-mouse-ctrl"
FACTORY_BACKUP_PATH = CONFIG_DIR / "factory_backup.json"


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ioc_type << 8) | nr


def _hidiocsfeature(length: int) -> int:
    return _ioc(3, ord("H"), 0x06, length)


def _hidiocgfeature(length: int) -> int:
    return _ioc(3, ord("H"), 0x07, length)


def _first_bit_set(val: int) -> int:
    for i in range(8):
        if val & (1 << i):
            return i
    return -1


def parse_hex_color(text: str) -> tuple[int, int, int]:
    s = text.strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(f"Expected 6-digit hex color like #FF0088, got: {text!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def format_hex_color(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def format_modifiers(mod_mask: int) -> list[str]:
    return [name for bit, name in MODIFIER_BITS if mod_mask & bit]


def parse_hotkey_string(combo: str) -> tuple[int, int]:
    """Parse 'Ctrl+Shift+C' or 'F5' into (modifier_mask, hid_usage)."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty hotkey string")
    mod_map = {
        "ctrl": 0x01, "lctrl": 0x01, "control": 0x01,
        "shift": 0x02, "lshift": 0x02,
        "alt": 0x04, "lalt": 0x04,
        "super": 0x08, "lsuper": 0x08, "win": 0x08, "meta": 0x08,
        "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "rsuper": 0x80,
    }
    mods = 0
    key_token = parts[-1]
    for tok in parts[:-1]:
        low = tok.lower()
        if low not in mod_map:
            raise ValueError(f"Unknown modifier: {tok!r}")
        mods |= mod_map[low]

    low_key = key_token.lower()
    if low_key in NAME_TO_HID_KEY:
        return mods, NAME_TO_HID_KEY[low_key]
    if low_key.startswith("0x"):
        return mods, int(low_key, 16) & 0xFF
    raise ValueError(f"Unknown key name: {key_token!r}")


def format_hotkey(mod_mask: int, hid_usage: int) -> str:
    mods = format_modifiers(mod_mask)
    key_name = HID_KEY_NAMES.get(hid_usage, f"0x{hid_usage:02X}")
    return "+".join([*mods, key_name])


def _parse_feature_report_sizes(desc: bytes) -> dict[int, int]:
    sizes: dict[int, int] = {}
    report_id = None
    report_size = 0
    report_count = 0
    i = 0
    while i < len(desc):
        b = desc[i]
        i += 1
        if b == 0xFE:
            if i + 1 >= len(desc):
                break
            i += 2 + desc[i]
            continue
        sz_code = b & 0x03
        dlen = 4 if sz_code == 3 else sz_code
        tag = b & 0xFC
        data = desc[i : i + dlen]
        i += dlen
        val = int.from_bytes(data, "little") if data else 0
        if tag == 0x84:
            report_id = val
        elif tag == 0x74:
            report_size = val
        elif tag == 0x94:
            report_count = val
        elif tag == 0xB0 and report_id is not None:
            sizes[report_id] = sizes.get(report_id, 0) + (report_size * report_count + 7) // 8 + 1
    return sizes


def find_mouse_hidraw() -> str:
    """Locate the /dev/hidrawX node exposing Sinowealth 258a:1007 154B/1152B reports."""
    for sys_path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uevent_file = Path(sys_path) / "device" / "uevent"
        if not uevent_file.exists():
            continue
        uevent = uevent_file.read_text(errors="ignore").upper()
        if f"{VID:04X}" not in uevent or f"{PID:04X}" not in uevent:
            continue
        desc = (Path(sys_path) / "device" / "report_descriptor").read_bytes()
        sizes = _parse_feature_report_sizes(desc)
        if sizes.get(REPORT_ID_CONFIG) == REPORT_LEN_CONFIG and sizes.get(REPORT_ID_BUTTONS_MACROS) == REPORT_LEN_BUTTONS_MACROS:
            return f"/dev/{Path(sys_path).name}"
    raise FileNotFoundError(
        "Sinowealth Game Mouse (258a:1007) vendor interface not found. "
        "Check USB connection."
    )


@dataclass
class DpiStage:
    enabled: bool = True
    dpi: int = 1200
    color: tuple[int, int, int] = (255, 0, 0)

    @property
    def dpi_index(self) -> int:
        if self.dpi in DPI_VALUES[1:]:
            return DPI_VALUES.index(self.dpi)
        # Nearest supported DPI
        best_idx = min(range(1, len(DPI_VALUES)), key=lambda idx: abs(DPI_VALUES[idx] - self.dpi))
        return best_idx


@dataclass
class LedConfig:
    effect: int = LED_EFFECT_NEON          # 0=Breath, 1=Neon, 2=Steady
    transition: int = LED_TRANSITION_BLINK # 0=None, 1=Blink, 2=Steady
    steady_brightness: int = 10            # 0..10 (0 = Off!)
    breath_speed: int = 4                  # 4..8 seconds
    neon_speed: float = 4.0                # 0.5..7.5 seconds (step 0.5)
    steady_time: float = 1.0               # 0.5..5.0 seconds (step 0.5)
    blink_frequency: int = 10              # 1..10
    blink_times: int = 7                   # 1..10
    neon_palette: list[tuple[int, int, int]] = field(default_factory=lambda: [
        (0xCB, 0x34, 0x78),
        (0xFF, 0xFF, 0x00),
        (0x00, 0xFF, 0x00),
        (0x00, 0xFF, 0xFF),
        (0x00, 0x00, 0xFF),
        (0xFF, 0x00, 0xFF),
        (0xFF, 0xFF, 0xFF),
    ])


@dataclass
class ButtonBinding:
    slot: int  # 1..10
    raw: bytes  # 4 bytes

    @property
    def action_nibble(self) -> int:
        return (self.raw[0] >> 4) & 0x0F

    @property
    def kind(self) -> str:
        if self.raw == b"\x00\x00\x00\x00":
            return "disabled"
        hi = self.action_nibble
        if hi == 0x1 and self.raw[1] in MOUSE_BUTTON_CODES:
            return "mouse"
        if hi == 0x6:
            return "key"
        if hi == 0x9:
            return "macro"
        if hi == 0x5:
            if self.raw[1] == 0x01:
                return "dpi_switch"
            if self.raw[1] == 0x02:
                return "mode_switch"
            return "raw"
        if hi == 0x4:
            if self.raw[1] == 0x20:
                return "hw_fn1"
            if self.raw[1] == 0x40:
                return "hw_fn2"
            return "raw"
        return "raw"

    def describe(self) -> str:
        k = self.kind
        if k == "disabled":
            return "Disabled"
        if k == "mouse":
            return f"Mouse: {MOUSE_BUTTON_CODES[self.raw[1]]}"
        if k == "key":
            return f"Hotkey: {format_hotkey(self.raw[1], self.raw[2])}"
        if k == "macro":
            macro_id = self.raw[1] & 0x0F
            mode = (self.raw[1] >> 4) & 0x0F
            rep = self.raw[2]
            mode_str = {1: "Once/Repeat", 2: "Until Released", 3: "Toggle"}.get(mode, f"Mode {mode}")
            extra = f" ×{rep}" if rep > 1 else ""
            return f"Macro #{macro_id} ({mode_str}{extra})"
        if k == "dpi_switch":
            return "DPI Switch"
        if k == "mode_switch":
            return "Profile / Mode Switch"
        if k == "hw_fn1":
            return "Hardware Fn 1 (0x4x 0x20)"
        if k == "hw_fn2":
            return "Hardware Fn 2 (0x4x 0x40)"
        return f"Raw ({self.raw.hex(' ').upper()})"

    @classmethod
    def make_disabled(cls, slot: int) -> ButtonBinding:
        return cls(slot=slot, raw=b"\x00\x00\x00\x00")

    @classmethod
    def make_mouse(cls, slot: int, mouse_code: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x10 | (slot & 0x0F), mouse_code & 0xFF, 0x00, 0x00]))

    @classmethod
    def make_key(cls, slot: int, modifiers: int, hid_usage: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x60 | (slot & 0x0F), modifiers & 0xFF, hid_usage & 0xFF, 0x00]))

    @classmethod
    def make_macro(cls, slot: int, macro_id: int, mode: int = 1, repeat: int = 0) -> ButtonBinding:
        b1 = ((mode & 0x0F) << 4) | (macro_id & 0x0F)
        return cls(slot=slot, raw=bytes([0x90 | (slot & 0x0F), b1, repeat & 0xFF, 0x00]))

    @classmethod
    def make_dpi_switch(cls, slot: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x50 | (slot & 0x0F), 0x01, 0x00, 0x00]))

    @classmethod
    def make_mode_switch(cls, slot: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x50 | (slot & 0x0F), 0x02, 0x00, 0x00]))

    @classmethod
    def make_hw_fn1(cls, slot: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x40 | (slot & 0x0F), 0x20, 0x00, 0x00]))

    @classmethod
    def make_hw_fn2(cls, slot: int) -> ButtonBinding:
        return cls(slot=slot, raw=bytes([0x40 | (slot & 0x0F), 0x40, 0x00, 0x00]))

    @classmethod
    def make_raw(cls, slot: int, raw_bytes: bytes) -> ButtonBinding:
        if len(raw_bytes) != 4:
            raise ValueError("Raw button binding must be exactly 4 bytes")
        return cls(slot=slot, raw=bytes(raw_bytes))


@dataclass
class MacroStep:
    code: int        # HID keyboard usage or 0xF0..0xF4 mouse click
    hold_ms: int = 15    # 1..127 ms
    delay_ms: int = 20   # 1..127 ms after release

    def label(self) -> str:
        name = MACRO_CODE_NAMES.get(self.code, f"0x{self.code:02X}")
        return f"{name} (hold {self.hold_ms}ms, wait {self.delay_ms}ms)"


@dataclass
class OnboardMacro:
    macro_id: int
    steps: list[MacroStep] = field(default_factory=list)


@dataclass
class MouseState:
    """Full parsed + raw-preserved representation of Report 0x04 and Report 0x06."""
    raw_04: bytearray
    raw_06: bytearray
    polling_rate: int
    active_dpi_stage: int  # 1..5
    dpi_stages: list[DpiStage]  # length 5
    led: LedConfig
    active_profile: int  # 1..3
    profiles: dict[int, list[ButtonBinding]]  # 1..3 -> list of 10 ButtonBindings
    macros: dict[int, OnboardMacro]  # macro_id -> OnboardMacro

    @classmethod
    def from_raw(cls, r04: bytes, r06: bytes) -> MouseState:
        if len(r04) != REPORT_LEN_CONFIG:
            raise ValueError(f"Invalid Report 0x04 length: {len(r04)}")
        if len(r06) != REPORT_LEN_BUTTONS_MACROS:
            raise ValueError(f"Invalid Report 0x06 length: {len(r06)}")

        b4 = bytearray(r04)
        b6 = bytearray(r06)

        # Polling rate at offset 8: 125 * 2^(b >> 4)
        rate_idx = (b4[8] >> 4) & 0x03
        polling_rate = 125 * (2 ** rate_idx)

        # Active DPI stage (1..5) in high nibble of byte 71 (0x47)
        active_dpi = (b4[71] >> 4) & 0x0F
        if not (1 <= active_dpi <= 5):
            active_dpi = 1

        # 5 DPI stages at bytes 74..78, colors at 100..114
        stages: list[DpiStage] = []
        for i in range(5):
            raw_dpi = b4[74 + i]
            enabled = (raw_dpi & 0x80) == 0
            dpi_idx = raw_dpi & 0x7F
            if not (1 <= dpi_idx < len(DPI_VALUES)):
                dpi_idx = 1
            c_off = 100 + i * 3
            color = (b4[c_off], b4[c_off + 1], b4[c_off + 2])
            stages.append(DpiStage(enabled=enabled, dpi=DPI_VALUES[dpi_idx], color=color))

        # LED settings at bytes 93..96 + 7-color Neon palette at 124..144
        led_ctrl = b4[93]
        trans_bit = _first_bit_set((led_ctrl >> 4) & 0x0F) - 1
        eff_bit = _first_bit_set(led_ctrl & 0x0F) - 1
        transition = trans_bit if trans_bit in (0, 1, 2) else LED_TRANSITION_NONE
        effect = eff_bit if eff_bit in (0, 1, 2) else LED_EFFECT_NEON

        blink_freq = 1
        steady_time = 1.0
        if transition == LED_TRANSITION_BLINK:
            blink_freq = max(1, min(10, b4[94]))
        elif transition == LED_TRANSITION_STEADY:
            steady_time = max(0.5, min(5.0, b4[94] * 0.5))

        blink_times = max(1, min(10, b4[95])) if b4[95] else 3

        spd_nibble = (b4[96] >> 4) & 0x0F
        breath_speed = 4
        neon_speed = 2.0
        steady_brightness = 10
        if effect == LED_EFFECT_BREATH:
            breath_speed = max(4, min(8, spd_nibble + 3))
        elif effect == LED_EFFECT_NEON:
            neon_speed = max(0.5, min(7.5, spd_nibble * 0.5))
        elif effect == LED_EFFECT_STEADY:
            steady_brightness = max(0, min(10, spd_nibble))

        neon_palette = []
        for i in range(7):
            off = 124 + i * 3
            neon_palette.append((b4[off], b4[off + 1], b4[off + 2]))

        led = LedConfig(
            effect=effect,
            transition=transition,
            steady_brightness=steady_brightness,
            breath_speed=breath_speed,
            neon_speed=neon_speed,
            steady_time=steady_time,
            blink_frequency=blink_freq,
            blink_times=blink_times,
            neon_palette=neon_palette,
        )

        # Report 0x06: Active profile at 0x0401 (1025), 3 profiles × 10 buttons at 0x0402..0x0479
        active_profile = b6[1025]
        if active_profile not in (1, 2, 3):
            active_profile = 1

        profiles: dict[int, list[ButtonBinding]] = {}
        for p in (1, 2, 3):
            base = 1026 + (p - 1) * 40
            p_buttons: list[ButtonBinding] = []
            for slot in range(1, 11):
                off = base + (slot - 1) * 4
                p_buttons.append(ButtonBinding(slot=slot, raw=bytes(b6[off : off + 4])))
            profiles[p] = p_buttons

        # Parse onboard macros from 0x0001..0x03FF
        macros = cls._parse_macros(b6)

        return cls(
            raw_04=b4,
            raw_06=b6,
            polling_rate=polling_rate,
            active_dpi_stage=active_dpi,
            dpi_stages=stages,
            led=led,
            active_profile=active_profile,
            profiles=profiles,
            macros=macros,
        )

    @staticmethod
    def _parse_macros(b6: bytearray) -> dict[int, OnboardMacro]:
        """Parse packed macro records starting at offset 0x0001 in Report 0x06.

        Verified against live hardware Macro #1:
          0001: 00 01 17  14 8f 14 14  08 e4 08 01  08 81 08 01  15 8a 15 78  f0 81 f0
          [0]=0x00, [1]=macro_id, [2]=end_offset (exclusive, in Report 0x06)
          Body: repeating [code, 0x80|hold_ms, code, delay_ms] (last step omits trailing delay_ms)
        """
        macros: dict[int, OnboardMacro] = {}
        pos = 1
        while pos + 3 < 1024:
            hdr_flag = b6[pos]
            macro_id = b6[pos + 1]
            end_pos = b6[pos + 2]
            if macro_id == 0 or end_pos <= pos + 3 or end_pos > 1024:
                break
            if hdr_flag != 0x00:
                break
            body = bytes(b6[pos + 3 : end_pos])
            steps: list[MacroStep] = []
            i = 0
            while i + 2 < len(body):
                code_dn = body[i]
                hold_raw = body[i + 1]
                code_up = body[i + 2]
                hold_ms = max(1, hold_raw & 0x7F)
                if i + 3 < len(body):
                    delay_ms = max(1, body[i + 3] & 0x7F)
                    i += 4
                else:
                    delay_ms = 10
                    i += 3
                steps.append(MacroStep(code=code_dn if code_dn == code_up else code_dn, hold_ms=hold_ms, delay_ms=delay_ms))
            macros[macro_id] = OnboardMacro(macro_id=macro_id, steps=steps)
            pos = end_pos
        return macros

    def _serialize_macros(self, b6: bytearray) -> None:
        # Clear macro area 0x0001..0x03FF
        for idx in range(1, 1024):
            b6[idx] = 0x00
        pos = 1
        for macro_id in sorted(self.macros.keys()):
            macro = self.macros[macro_id]
            if not macro.steps:
                continue
            body = bytearray()
            for idx, step in enumerate(macro.steps):
                hold = max(1, min(127, int(step.hold_ms)))
                body.append(step.code & 0xFF)
                body.append(0x80 | hold)
                body.append(step.code & 0xFF)
                if idx < len(macro.steps) - 1:
                    delay = max(1, min(127, int(step.delay_ms)))
                    body.append(delay)
            end_pos = pos + 3 + len(body)
            if end_pos > 255:
                # Single-byte end_pos limit in header
                raise ValueError(
                    f"Macro #{macro_id} exceeds single-byte onboard macro space (end offset {end_pos} > 255). "
                    "Shorten macro to ~60 steps total."
                )
            b6[pos] = 0x00
            b6[pos + 1] = macro_id & 0xFF
            b6[pos + 2] = end_pos & 0xFF
            b6[pos + 3 : end_pos] = body
            pos = end_pos

    def to_raw_04(self) -> bytes:
        b4 = bytearray(self.raw_04)
        b4[0] = REPORT_ID_CONFIG

        # Polling rate
        rate_idx = POLLING_RATES.index(self.polling_rate) if self.polling_rate in POLLING_RATES else 3
        b4[8] = ((rate_idx & 0x03) << 4) | 0x0C

        # Active DPI stage (1..5) + count (5)
        enabled_indices = [i + 1 for i, s in enumerate(self.dpi_stages) if s.enabled]
        if not enabled_indices:
            raise ValueError("At least one DPI stage must remain enabled.")
        if self.active_dpi_stage not in enabled_indices:
            self.active_dpi_stage = enabled_indices[0]
        b4[71] = ((self.active_dpi_stage & 0x0F) << 4) | (b4[71] & 0x0F or 0x05)

        # DPI stages & colors
        for i, stage in enumerate(self.dpi_stages[:5]):
            flag = 0x00 if stage.enabled else 0x80
            b4[74 + i] = flag | (stage.dpi_index & 0x7F)
            c_off = 100 + i * 3
            b4[c_off : c_off + 3] = bytes(stage.color)

        # LED settings
        n1 = (1 << (self.led.transition + 1)) & 0x0F
        n2 = (1 << (self.led.effect + 1)) & 0x0F
        b4[93] = (n1 << 4) | n2

        if self.led.transition == LED_TRANSITION_BLINK:
            b4[94] = max(1, min(10, int(self.led.blink_frequency)))
        elif self.led.transition == LED_TRANSITION_STEADY:
            b4[94] = max(1, min(10, int(round(self.led.steady_time / 0.5))))
        else:
            b4[94] = 0

        b4[95] = max(1, min(10, int(self.led.blink_times)))

        if self.led.effect == LED_EFFECT_BREATH:
            spd_nibble = max(1, min(5, int(self.led.breath_speed) - 3))
        elif self.led.effect == LED_EFFECT_NEON:
            spd_nibble = max(1, min(15, int(round(self.led.neon_speed / 0.5))))
        else:  # Steady (0 = Off .. 10 = 100%)
            spd_nibble = max(0, min(10, int(self.led.steady_brightness)))
        b4[96] = ((spd_nibble & 0x0F) << 4) | 0x02

        # Preserve 97..99 = 04 00 00
        b4[97:100] = b"\x04\x00\x00"

        # 7-color Neon palette
        for i, rgb in enumerate(self.led.neon_palette[:7]):
            off = 124 + i * 3
            b4[off : off + 3] = bytes(rgb)

        return bytes(b4)

    def to_raw_06(self, allow_no_left_click: bool = False) -> bytes:
        b6 = bytearray(self.raw_06)
        b6[0] = REPORT_ID_BUTTONS_MACROS

        if not allow_no_left_click:
            active_btns = self.profiles.get(self.active_profile, [])
            has_left = any(b.kind == "mouse" and b.raw[1] == 0xF0 for b in active_btns)
            if not has_left:
                raise ValueError(
                    f"Safety check: Profile {self.active_profile} has no button assigned to Left Click! "
                    "Assign at least one button to Left Click first."
                )

        # Macros
        self._serialize_macros(b6)

        # Active profile
        b6[1024] = 0x00
        b6[1025] = self.active_profile if self.active_profile in (1, 2, 3) else 1

        # Profiles 1..3 buttons
        for p in (1, 2, 3):
            base = 1026 + (p - 1) * 40
            for idx, btn in enumerate(self.profiles[p][:10]):
                off = base + idx * 4
                b6[off : off + 4] = btn.raw

        return bytes(b6)

    def clone(self) -> MouseState:
        return copy.deepcopy(self)

    def to_backup_dict(self) -> dict[str, Any]:
        return {
            "vid": f"{VID:04x}",
            "pid": f"{PID:04x}",
            "report_04": self.to_raw_04().hex(),
            "report_06": self.to_raw_06(allow_no_left_click=True).hex(),
        }


class SinowealthT7Mouse:
    """Direct hidraw interface to Sinowealth 258a:1007 Gaming Mouse."""

    def __init__(self, hidraw_path: str | None = None) -> None:
        self.path = hidraw_path or find_mouse_hidraw()

    def _get_feature(self, fd: int, report_id: int, length: int) -> bytes:
        last_err: Exception | None = None
        for _ in range(3):
            try:
                buf = bytearray(length)
                buf[0] = report_id
                rc = fcntl.ioctl(fd, _hidiocgfeature(length), buf, True)
                if rc == length:
                    return bytes(buf)
                last_err = OSError(f"Short read on report {report_id:#x}: got {rc}/{length}")
            except OSError as e:
                last_err = e
            time.sleep(0.08)
        raise OSError(f"Failed to read report {report_id:#x} from {self.path}: {last_err}")

    def _set_feature(self, fd: int, payload: bytes) -> None:
        last_err: Exception | None = None
        for _ in range(3):
            try:
                buf = bytearray(payload)
                rc = fcntl.ioctl(fd, _hidiocsfeature(len(buf)), buf, True)
                if rc == len(buf):
                    time.sleep(0.08)
                    return
                last_err = OSError(f"Short write on report {payload[0]:#x}: wrote {rc}/{len(buf)}")
            except OSError as e:
                last_err = e
            time.sleep(0.08)
        raise OSError(f"Failed to write report {payload[0]:#x} to {self.path}: {last_err}")

    def _get_feature_stable(self, fd: int, report_id: int, length: int) -> bytes:
        """Read a feature report until two consecutive reads match identically.

        This Sinowealth 258a:1007 8051 MCU has an 8-byte USB FIFO race when the
        mouse moves during a multi-packet GET_FEATURE transfer (especially the
        1152-byte Report 0x06), causing live X/Y packets to overwrite 8-byte
        chunks of the read buffer. Requiring two identical consecutive reads
        prevents reading or writing back corrupted EEPROM data.
        """
        prev: bytes | None = None
        for _ in range(8):
            cur = self._get_feature(fd, report_id, length)
            if prev is not None and cur == prev:
                return cur
            prev = cur
            time.sleep(0.05)
        raise OSError(
            f"Unstable read on report {report_id:#x} (mouse was moving during read — "
            "hold the mouse still for a moment and retry)"
        )

    def read_raw(self) -> tuple[bytes, bytes]:
        fd = os.open(self.path, os.O_RDWR)
        try:
            r04 = self._get_feature_stable(fd, REPORT_ID_CONFIG, REPORT_LEN_CONFIG)
            r06 = self._get_feature_stable(fd, REPORT_ID_BUTTONS_MACROS, REPORT_LEN_BUTTONS_MACROS)
            self._ensure_factory_backup(r04, r06)
            return r04, r06
        finally:
            os.close(fd)

    def read_state(self) -> MouseState:
        r04, r06 = self.read_raw()
        return MouseState.from_raw(r04, r06)

    def write_raw(self, r04: bytes | None = None, r06: bytes | None = None) -> None:
        fd = os.open(self.path, os.O_RDWR)
        try:
            if r04 is not None:
                if len(r04) != REPORT_LEN_CONFIG:
                    raise ValueError(f"Expected {REPORT_LEN_CONFIG} bytes for Report 0x04")
                self._set_feature(fd, r04)
            if r06 is not None:
                if len(r06) != REPORT_LEN_BUTTONS_MACROS:
                    raise ValueError(f"Expected {REPORT_LEN_BUTTONS_MACROS} bytes for Report 0x06")
                self._set_feature(fd, r06)
        finally:
            os.close(fd)

    def write_state(
        self,
        state: MouseState,
        write_config: bool = True,
        write_buttons: bool = True,
        allow_no_left_click: bool = False,
    ) -> None:
        r04 = state.to_raw_04() if write_config else None
        r06 = state.to_raw_06(allow_no_left_click=allow_no_left_click) if write_buttons else None
        self.write_raw(r04=r04, r06=r06)

    @staticmethod
    def _ensure_factory_backup(r04: bytes, r06: bytes) -> None:
        if FACTORY_BACKUP_PATH.exists():
            return
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        # Prefer repo-captured untouched snapshot if it exists
        repo_dump = Path(__file__).resolve().parent / "factory_raw_dump.json"
        if repo_dump.exists():
            FACTORY_BACKUP_PATH.write_text(repo_dump.read_text())
        else:
            FACTORY_BACKUP_PATH.write_text(json.dumps({
                "report_04": r04.hex(),
                "report_06": r06.hex(),
            }, indent=2))

    def restore_from_file(self, backup_path: Path) -> MouseState:
        data = json.loads(backup_path.read_text())
        r04 = bytes.fromhex(data["report_04"])
        r06 = bytes.fromhex(data["report_06"])
        self.write_raw(r04=r04, r06=r06)
        return self.read_state()
