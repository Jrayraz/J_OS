#!/usr/bin/env python3
"""Sinowealth Mouse Studio — Native GTK4 / Libadwaita GUI for Sinowealth 258a:1007 Gaming Mouse.

Controls all onboard hardware capabilities:
  - RGB Lighting modes (Off, Steady, Breathing, Neon), speed, brightness, DPI feedback, 7-color palette
  - USB Polling Rate (125 / 250 / 500 / 1000 Hz) & 5 DPI stages (500–7200 DPI) + per-stage colors
  - 3 Onboard Profiles × 10 Remappable Buttons (Mouse, Keyboard Hotkeys w/ live capture, Macros, HW functions)
  - Onboard Hardware Macro Editor + Factory Backup / Restore
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from sinowealth_t7 import (
    BUTTON_SLOT_LABELS,
    DPI_VALUES,
    FACTORY_BACKUP_PATH,
    HID_KEY_NAMES,
    LED_EFFECT_BREATH,
    LED_EFFECT_NEON,
    LED_EFFECT_STEADY,
    LED_TRANSITION_BLINK,
    LED_TRANSITION_NONE,
    LED_TRANSITION_STEADY,
    MACRO_CODE_NAMES,
    MOUSE_BUTTON_CODES,
    POLLING_RATES,
    ButtonBinding,
    MacroStep,
    MouseState,
    OnboardMacro,
    SinowealthT7Mouse,
    format_hex_color,
    format_hotkey,
)

APP_ID = "org.jos.SinowealthMouseStudio"
APP_TITLE = "Sinowealth Mouse Studio"

APP_CSS = """
.status-banner {
    padding: 8px 14px;
    border-radius: 10px;
    background-color: alpha(@accent_bg_color, 0.12);
}
.status-pill {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    background-color: alpha(@window_fg_color, 0.08);
}
.dirty-pill {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
    background-color: alpha(@warning_bg_color, 0.25);
    color: @warning_color;
}
.ok-pill {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
    background-color: alpha(@success_bg_color, 0.22);
    color: @success_color;
}
.palette-box {
    padding: 8px 0;
}
.mono {
    font-family: monospace;
}
"""

NEON_PRESETS: dict[str, list[tuple[int, int, int]]] = {
    "Factory Rainbow": [
        (0xCB, 0x34, 0x78), (0xFF, 0xFF, 0x00), (0x00, 0xFF, 0x00),
        (0x00, 0xFF, 0xFF), (0x00, 0x00, 0xFF), (0xFF, 0x00, 0xFF), (0xFF, 0xFF, 0xFF),
    ],
    "Cyberpunk": [
        (0xFF, 0x00, 0x80), (0x00, 0xF0, 0xFF), (0x9B, 0x00, 0xFF),
        (0xFF, 0xE6, 0x00), (0xFF, 0x00, 0x55), (0x00, 0xB8, 0xFF), (0xFF, 0x2A, 0xD4),
    ],
    "Ice Ocean": [
        (0x00, 0x22, 0xFF), (0x00, 0x88, 0xFF), (0x00, 0xDD, 0xFF),
        (0x00, 0xFF, 0xCC), (0x88, 0xEE, 0xFF), (0x22, 0x66, 0xFF), (0xE0, 0xF8, 0xFF),
    ],
    "Solar Fire": [
        (0xFF, 0x00, 0x00), (0xFF, 0x33, 0x00), (0xFF, 0x66, 0x00),
        (0xFF, 0x99, 0x00), (0xFF, 0xCC, 0x00), (0xFF, 0x44, 0x00), (0xFF, 0xEE, 0x44),
    ],
    "Emerald Matrix": [
        (0x00, 0xFF, 0x00), (0x00, 0xCC, 0x33), (0x33, 0xFF, 0x66),
        (0x00, 0xFF, 0x88), (0x00, 0x88, 0x22), (0x66, 0xFF, 0x00), (0x00, 0xFF, 0x44),
    ],
    "Sunset": [
        (0xFF, 0x22, 0x44), (0xFF, 0x66, 0x22), (0xFF, 0xAA, 0x22),
        (0xFF, 0x44, 0xAA), (0xAA, 0x22, 0xFF), (0x44, 0x22, 0xCC), (0xFF, 0x88, 0x66),
    ],
}

# Sorted lists for dropdowns
SORTED_HID_KEYS: list[tuple[int, str]] = sorted(
    [(k, v) for k, v in HID_KEY_NAMES.items() if k < 0xE0],
    key=lambda x: x[0],
)
SORTED_MACRO_CODES: list[tuple[int, str]] = (
    [(0xF0, "Mouse Left"), (0xF1, "Mouse Right"), (0xF2, "Mouse Middle"), (0xF3, "Mouse Back"), (0xF4, "Mouse Forward")]
    + SORTED_HID_KEYS
)

GDK_SPECIAL_TO_HID: dict[int, int] = {
    Gdk.KEY_Return: 0x28, Gdk.KEY_Escape: 0x29, Gdk.KEY_BackSpace: 0x2A,
    Gdk.KEY_Tab: 0x2B, Gdk.KEY_space: 0x2C,
    Gdk.KEY_minus: 0x2D, Gdk.KEY_underscore: 0x2D,
    Gdk.KEY_equal: 0x2E, Gdk.KEY_plus: 0x2E,
    Gdk.KEY_bracketleft: 0x2F, Gdk.KEY_braceleft: 0x2F,
    Gdk.KEY_bracketright: 0x30, Gdk.KEY_braceright: 0x30,
    Gdk.KEY_backslash: 0x31, Gdk.KEY_bar: 0x31,
    Gdk.KEY_semicolon: 0x33, Gdk.KEY_colon: 0x33,
    Gdk.KEY_apostrophe: 0x34, Gdk.KEY_quotedbl: 0x34,
    Gdk.KEY_grave: 0x35, Gdk.KEY_asciitilde: 0x35,
    Gdk.KEY_comma: 0x36, Gdk.KEY_less: 0x36,
    Gdk.KEY_period: 0x37, Gdk.KEY_greater: 0x37,
    Gdk.KEY_slash: 0x38, Gdk.KEY_question: 0x38,
    Gdk.KEY_Caps_Lock: 0x39,
    Gdk.KEY_F1: 0x3A, Gdk.KEY_F2: 0x3B, Gdk.KEY_F3: 0x3C, Gdk.KEY_F4: 0x3D,
    Gdk.KEY_F5: 0x3E, Gdk.KEY_F6: 0x3F, Gdk.KEY_F7: 0x40, Gdk.KEY_F8: 0x41,
    Gdk.KEY_F9: 0x42, Gdk.KEY_F10: 0x43, Gdk.KEY_F11: 0x44, Gdk.KEY_F12: 0x45,
    Gdk.KEY_Print: 0x46, Gdk.KEY_Scroll_Lock: 0x47, Gdk.KEY_Pause: 0x48,
    Gdk.KEY_Insert: 0x49, Gdk.KEY_Home: 0x4A, Gdk.KEY_Page_Up: 0x4B,
    Gdk.KEY_Delete: 0x4C, Gdk.KEY_End: 0x4D, Gdk.KEY_Page_Down: 0x4E,
    Gdk.KEY_Right: 0x4F, Gdk.KEY_Left: 0x50, Gdk.KEY_Down: 0x51, Gdk.KEY_Up: 0x52,
    Gdk.KEY_Num_Lock: 0x53,
    Gdk.KEY_KP_Divide: 0x54, Gdk.KEY_KP_Multiply: 0x55,
    Gdk.KEY_KP_Subtract: 0x56, Gdk.KEY_KP_Add: 0x57, Gdk.KEY_KP_Enter: 0x58,
    Gdk.KEY_KP_1: 0x59, Gdk.KEY_KP_2: 0x5A, Gdk.KEY_KP_3: 0x5B,
    Gdk.KEY_KP_4: 0x5C, Gdk.KEY_KP_5: 0x5D, Gdk.KEY_KP_6: 0x5E,
    Gdk.KEY_KP_7: 0x5F, Gdk.KEY_KP_8: 0x60, Gdk.KEY_KP_9: 0x61,
    Gdk.KEY_KP_0: 0x62, Gdk.KEY_KP_Decimal: 0x63,
    Gdk.KEY_Menu: 0x65,
}

MODIFIER_KEYVALS = {
    Gdk.KEY_Control_L, Gdk.KEY_Control_R,
    Gdk.KEY_Shift_L, Gdk.KEY_Shift_R,
    Gdk.KEY_Alt_L, Gdk.KEY_Alt_R,
    Gdk.KEY_Super_L, Gdk.KEY_Super_R,
    Gdk.KEY_Meta_L, Gdk.KEY_Meta_R,
}


def gdk_keyval_to_hid(keyval: int) -> int | None:
    if keyval in GDK_SPECIAL_TO_HID:
        return GDK_SPECIAL_TO_HID[keyval]
    # Letters a-z / A-Z
    if ord("a") <= keyval <= ord("z"):
        return 0x04 + (keyval - ord("a"))
    if ord("A") <= keyval <= ord("Z"):
        return 0x04 + (keyval - ord("A"))
    # Digits 1..9, 0
    if ord("1") <= keyval <= ord("9"):
        return 0x1E + (keyval - ord("1"))
    if keyval == ord("0"):
        return 0x27
    # Shifted digits !@#$%^&*()
    shifted = "!@#$%^&*()"
    if 32 <= keyval < 127 and chr(keyval) in shifted:
        idx = shifted.index(chr(keyval))
        return 0x27 if idx == 9 else 0x1E + idx
    return None


def gdk_mods_to_hid(state: Gdk.ModifierType) -> int:
    mods = 0
    if state & Gdk.ModifierType.CONTROL_MASK:
        mods |= 0x01
    if state & Gdk.ModifierType.SHIFT_MASK:
        mods |= 0x02
    if state & Gdk.ModifierType.ALT_MASK:
        mods |= 0x04
    if state & Gdk.ModifierType.SUPER_MASK:
        mods |= 0x08
    return mods


def rgb_to_rgba(rgb: tuple[int, int, int]) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    rgba.red = rgb[0] / 255.0
    rgba.green = rgb[1] / 255.0
    rgba.blue = rgb[2] / 255.0
    rgba.alpha = 1.0
    return rgba


def rgba_to_rgb(rgba: Gdk.RGBA) -> tuple[int, int, int]:
    return (
        max(0, min(255, int(round(rgba.red * 255)))),
        max(0, min(255, int(round(rgba.green * 255)))),
        max(0, min(255, int(round(rgba.blue * 255)))),
    )


class KeyCaptureDialog(Adw.Window):
    """Modal dialog that listens for a single key press (+ modifiers) and returns HID codes."""

    def __init__(self, parent: Gtk.Window, on_captured: Callable[[int, int], None], allow_mods: bool = True) -> None:
        super().__init__(transient_for=parent, modal=True, resizable=False)
        self.set_title("Capture Key")
        self.set_default_size(360, 180)
        self._on_captured = on_captured
        self._allow_mods = allow_mods

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)

        title = Gtk.Label(label="Press any key combination now…")
        title.add_css_class("title-3")
        box.append(title)

        sub_txt = (
            "Hold Ctrl / Shift / Alt / Super and press a key.\nPress Esc alone to cancel."
            if allow_mods
            else "Press a single keyboard key to add to the macro.\nPress Esc to cancel."
        )
        sub = Gtk.Label(label=sub_txt, justify=Gtk.Justification.CENTER)
        sub.add_css_class("dim-label")
        box.append(sub)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.set_halign(Gtk.Align.CENTER)
        cancel_btn.connect("clicked", lambda *_: self.close())
        box.append(cancel_btn)

        self.set_content(box)

        ctrl = Gtk.EventControllerKey()
        ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(ctrl)

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if keyval in MODIFIER_KEYVALS:
            return False
        mods = gdk_mods_to_hid(state) if self._allow_mods else 0
        if keyval == Gdk.KEY_Escape and mods == 0:
            self.close()
            return True
        hid = gdk_keyval_to_hid(keyval)
        if hid is not None:
            self._on_captured(mods, hid)
            self.close()
            return True
        return False


class MouseStudioWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title=APP_TITLE)
        self.set_default_size(940, 740)

        self.mouse: SinowealthT7Mouse | None = None
        self.state: MouseState | None = None
        self._updating_ui = False
        self._dirty = False
        self._editing_profile = 3
        self._editing_macro_id = 1

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        # Header Bar
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        self._view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self._view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        # Left header buttons: Refresh
        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Re-read current settings from mouse")
        refresh_btn.connect("clicked", lambda *_: self._reload_from_mouse())
        header.pack_start(refresh_btn)

        # Right header buttons: Menu + Apply
        menu = Gio.Menu()
        menu.append("Export Backup JSON…", "win.export_backup")
        menu.append("Import Backup JSON…", "win.import_backup")
        menu.append("Restore Factory Backup", "win.restore_factory")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        header.pack_end(menu_btn)

        self._apply_btn = Gtk.Button(label="Apply to Mouse")
        self._apply_btn.add_css_class("suggested-action")
        self._apply_btn.connect("clicked", lambda *_: self._apply_to_mouse())
        header.pack_end(self._apply_btn)

        self._register_actions()

        # Main vertical layout: status strip + view stack
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        toolbar_view.set_content(outer)

        # Status strip
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_bar.add_css_class("status-banner")
        status_bar.set_margin_top(10)
        status_bar.set_margin_bottom(6)
        status_bar.set_margin_start(16)
        status_bar.set_margin_end(16)

        self._dev_label = Gtk.Label(label="Detecting mouse…", xalign=0)
        self._dev_label.set_hexpand(True)
        status_bar.append(self._dev_label)

        self._pill_profile = Gtk.Label(label="Profile —")
        self._pill_profile.add_css_class("status-pill")
        status_bar.append(self._pill_profile)

        self._pill_dpi = Gtk.Label(label="DPI —")
        self._pill_dpi.add_css_class("status-pill")
        status_bar.append(self._pill_dpi)

        self._pill_rate = Gtk.Label(label="Hz —")
        self._pill_rate.add_css_class("status-pill")
        status_bar.append(self._pill_rate)

        self._pill_sync = Gtk.Label(label="Synced")
        self._pill_sync.add_css_class("ok-pill")
        status_bar.append(self._pill_sync)

        outer.append(status_bar)

        self._view_stack.set_vexpand(True)
        outer.append(self._view_stack)

        # Build the 4 tabs
        self._build_lighting_tab()
        self._build_dpi_tab()
        self._build_buttons_tab()
        self._build_macros_tab()

        # Bottom switcher bar for narrow windows
        bottom_bar = Adw.ViewSwitcherBar()
        bottom_bar.set_stack(self._view_stack)
        toolbar_view.add_bottom_bar(bottom_bar)

        GLib.idle_add(self._reload_from_mouse)

    def _register_actions(self) -> None:
        for name, cb in [
            ("export_backup", self._on_export_backup),
            ("import_backup", self._on_import_backup),
            ("restore_factory", self._on_restore_factory),
        ]:
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)

    def _toast(self, msg: str, timeout: int = 3) -> None:
        self._toast_overlay.add_toast(Adw.Toast(title=msg, timeout=timeout))

    def _mark_dirty(self, dirty: bool = True) -> None:
        self._dirty = dirty
        if dirty:
            self._pill_sync.set_label("Unsaved changes")
            self._pill_sync.remove_css_class("ok-pill")
            self._pill_sync.add_css_class("dirty-pill")
        else:
            self._pill_sync.set_label("Synced with mouse")
            self._pill_sync.remove_css_class("dirty-pill")
            self._pill_sync.add_css_class("ok-pill")

    # ------------------------------------------------------------------
    # TAB 1: LIGHTING & RGB
    # ------------------------------------------------------------------
    def _build_lighting_tab(self) -> None:
        page = Adw.PreferencesPage()
        self._view_stack.add_titled_with_icon(page, "lighting", "Lighting", "weather-clear-symbolic")

        # Main Effect Group
        grp_main = Adw.PreferencesGroup(
            title="Main RGB Lighting",
            description="Controls the mouse body/wheel RGB LEDs saved directly in onboard memory.",
        )
        page.add(grp_main)

        self._led_effect_row = Adw.ComboRow(title="Lighting Effect")
        self._led_effect_row.set_model(Gtk.StringList.new([
            "Off (LEDs Disabled)",
            "Steady (Solid Color)",
            "Breathing",
            "Neon (7-Color RGB Cycle)",
        ]))
        self._led_effect_row.connect("notify::selected", self._on_led_changed)
        grp_main.add(self._led_effect_row)

        self._solid_color_row = Adw.ActionRow(
            title="Solid / Active Stage Color",
            subtitle="Sets the active DPI stage RGB color (shown immediately in Steady mode)",
        )
        self._solid_color_btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
        self._solid_color_btn.set_valign(Gtk.Align.CENTER)
        self._solid_color_btn.connect("notify::rgba", self._on_solid_color_changed)
        self._solid_color_row.add_suffix(self._solid_color_btn)
        grp_main.add(self._solid_color_row)

        self._brightness_row = Adw.SpinRow.new_with_range(0, 10, 1)
        self._brightness_row.set_title("Steady Brightness")
        self._brightness_row.set_subtitle("0 = Off, 10 = Maximum brightness")
        self._brightness_row.connect("notify::value", self._on_led_changed)
        grp_main.add(self._brightness_row)

        self._breath_speed_row = Adw.SpinRow.new_with_range(4, 8, 1)
        self._breath_speed_row.set_title("Breathing Cycle Time (seconds)")
        self._breath_speed_row.set_subtitle("4s (faster) to 8s (slower)")
        self._breath_speed_row.connect("notify::value", self._on_led_changed)
        grp_main.add(self._breath_speed_row)

        self._neon_speed_row = Adw.SpinRow.new_with_range(0.5, 7.5, 0.5)
        self._neon_speed_row.set_digits(1)
        self._neon_speed_row.set_title("Neon Cycle Speed (seconds)")
        self._neon_speed_row.set_subtitle("0.5s (fastest) to 7.5s (slowest)")
        self._neon_speed_row.connect("notify::value", self._on_led_changed)
        grp_main.add(self._neon_speed_row)

        # DPI Transition Feedback Group
        grp_trans = Adw.PreferencesGroup(
            title="DPI Switch Visual Feedback",
            description="What the LEDs do briefly when you press the mouse's DPI button.",
        )
        page.add(grp_trans)

        self._trans_row = Adw.ComboRow(title="Transition Effect")
        self._trans_row.set_model(Gtk.StringList.new(["None", "Blink", "Steady Flash"]))
        self._trans_row.connect("notify::selected", self._on_led_changed)
        grp_trans.add(self._trans_row)

        self._blink_freq_row = Adw.SpinRow.new_with_range(1, 10, 1)
        self._blink_freq_row.set_title("Blink Frequency")
        self._blink_freq_row.connect("notify::value", self._on_led_changed)
        grp_trans.add(self._blink_freq_row)

        self._blink_times_row = Adw.SpinRow.new_with_range(1, 10, 1)
        self._blink_times_row.set_title("Blink Count")
        self._blink_times_row.connect("notify::value", self._on_led_changed)
        grp_trans.add(self._blink_times_row)

        self._steady_time_row = Adw.SpinRow.new_with_range(0.5, 5.0, 0.5)
        self._steady_time_row.set_digits(1)
        self._steady_time_row.set_title("Steady Flash Duration (seconds)")
        self._steady_time_row.connect("notify::value", self._on_led_changed)
        grp_trans.add(self._steady_time_row)

        # 7-Color Neon Palette Group
        grp_pal = Adw.PreferencesGroup(
            title="7-Color Neon / Cycle Palette",
            description="Customize all 7 colors cycled in Neon mode, or pick a quick theme.",
        )
        page.add(grp_pal)

        pal_row = Adw.ActionRow(title="Palette Swatches (1 – 7)")
        swatches_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        swatches_box.add_css_class("palette-box")
        swatches_box.set_valign(Gtk.Align.CENTER)
        self._neon_color_btns: list[Gtk.ColorDialogButton] = []
        for idx in range(7):
            cbtn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
            cbtn.set_tooltip_text(f"Neon Palette Color #{idx + 1}")
            cbtn.connect("notify::rgba", self._on_neon_palette_changed, idx)
            swatches_box.append(cbtn)
            self._neon_color_btns.append(cbtn)
        pal_row.add_suffix(swatches_box)
        grp_pal.add(pal_row)

        preset_row = Adw.ActionRow(title="Quick Color Themes")
        preset_flow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        preset_flow.set_valign(Gtk.Align.CENTER)
        for pname in NEON_PRESETS:
            pbtn = Gtk.Button(label=pname)
            pbtn.connect("clicked", self._on_neon_preset_clicked, pname)
            preset_flow.append(pbtn)
        preset_row.add_suffix(preset_flow)
        grp_pal.add(preset_row)

    def _update_led_widget_visibility(self) -> None:
        eff_sel = self._led_effect_row.get_selected()
        self._solid_color_row.set_visible(eff_sel in (1, 2))
        self._brightness_row.set_visible(eff_sel == 1)
        self._breath_speed_row.set_visible(eff_sel == 2)
        self._neon_speed_row.set_visible(eff_sel == 3)

        tr_sel = self._trans_row.get_selected()
        self._blink_freq_row.set_visible(tr_sel == 1)
        self._blink_times_row.set_visible(tr_sel == 1)
        self._steady_time_row.set_visible(tr_sel == 2)

    def _on_led_changed(self, *_args) -> None:
        if self._updating_ui or self.state is None:
            return
        self._update_led_widget_visibility()
        led = self.state.led
        eff_sel = self._led_effect_row.get_selected()
        if eff_sel == 0:
            led.effect = LED_EFFECT_STEADY
            led.steady_brightness = 0
        elif eff_sel == 1:
            led.effect = LED_EFFECT_STEADY
            val = int(self._brightness_row.get_value())
            if val == 0:
                val = 10
                self._updating_ui = True
                self._brightness_row.set_value(10)
                self._updating_ui = False
            led.steady_brightness = val
        elif eff_sel == 2:
            led.effect = LED_EFFECT_BREATH
            led.breath_speed = int(self._breath_speed_row.get_value())
        elif eff_sel == 3:
            led.effect = LED_EFFECT_NEON
            led.neon_speed = round(float(self._neon_speed_row.get_value()) * 2) / 2.0

        tr_sel = self._trans_row.get_selected()
        led.transition = [LED_TRANSITION_NONE, LED_TRANSITION_BLINK, LED_TRANSITION_STEADY][tr_sel]
        led.blink_frequency = int(self._blink_freq_row.get_value())
        led.blink_times = int(self._blink_times_row.get_value())
        led.steady_time = round(float(self._steady_time_row.get_value()) * 2) / 2.0
        self._mark_dirty(True)

    def _on_solid_color_changed(self, btn: Gtk.ColorDialogButton, _pspec) -> None:
        if self._updating_ui or self.state is None:
            return
        rgb = rgba_to_rgb(btn.get_rgba())
        idx = self.state.active_dpi_stage - 1
        self.state.dpi_stages[idx].color = rgb
        self._updating_ui = True
        self._dpi_rows[idx]["color"].set_rgba(rgb_to_rgba(rgb))
        self._updating_ui = False
        self._mark_dirty(True)

    def _on_neon_palette_changed(self, btn: Gtk.ColorDialogButton, _pspec, idx: int) -> None:
        if self._updating_ui or self.state is None:
            return
        self.state.led.neon_palette[idx] = rgba_to_rgb(btn.get_rgba())
        self._mark_dirty(True)

    def _on_neon_preset_clicked(self, _btn: Gtk.Button, preset_name: str) -> None:
        if self.state is None:
            return
        colors = NEON_PRESETS[preset_name]
        self.state.led.neon_palette = list(colors)
        self.state.led.effect = LED_EFFECT_NEON
        self._updating_ui = True
        self._led_effect_row.set_selected(3)
        for idx, rgb in enumerate(colors):
            self._neon_color_btns[idx].set_rgba(rgb_to_rgba(rgb))
        self._update_led_widget_visibility()
        self._updating_ui = False
        self._mark_dirty(True)
        self._toast(f"Loaded '{preset_name}' palette — click Apply to Mouse")

    # ------------------------------------------------------------------
    # TAB 2: DPI & POLLING RATE
    # ------------------------------------------------------------------
    def _build_dpi_tab(self) -> None:
        page = Adw.PreferencesPage()
        self._view_stack.add_titled_with_icon(page, "dpi", "DPI & Sensor", "input-mouse-symbolic")

        grp_rate = Adw.PreferencesGroup(
            title="USB Polling Rate",
            description="Higher polling rates reduce input latency (1000 Hz = 1 ms).",
        )
        page.add(grp_rate)

        rate_row = Adw.ActionRow(title="Report Rate")
        rate_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        rate_box.add_css_class("linked")
        rate_box.set_valign(Gtk.Align.CENTER)
        self._rate_btns: dict[int, Gtk.ToggleButton] = {}
        first_btn: Gtk.ToggleButton | None = None
        for hz in POLLING_RATES:
            tb = Gtk.ToggleButton(label=f"{hz} Hz")
            if first_btn is None:
                first_btn = tb
            else:
                tb.set_group(first_btn)
            tb.connect("toggled", self._on_rate_toggled, hz)
            rate_box.append(tb)
            self._rate_btns[hz] = tb
        rate_row.add_suffix(rate_box)
        grp_rate.add(rate_row)

        grp_dpi = Adw.PreferencesGroup(
            title="Onboard DPI Stages (1 – 5)",
            description="Select the active stage, enable/disable stages, set DPI (500–7200), and assign each stage's LED indicator color.",
        )
        page.add(grp_dpi)

        dpi_labels = [f"{d} DPI" for d in DPI_VALUES[1:]]
        self._dpi_rows: list[dict[str, Gtk.Widget]] = []
        active_group: Gtk.CheckButton | None = None
        for i in range(5):
            row = Adw.ActionRow(title=f"DPI Stage {i + 1}")
            radio = Gtk.CheckButton()
            radio.set_tooltip_text("Make this the active DPI stage")
            if active_group is None:
                active_group = radio
            else:
                radio.set_group(active_group)
            radio.connect("toggled", self._on_dpi_active_toggled, i + 1)
            row.add_prefix(radio)

            cbtn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
            cbtn.set_valign(Gtk.Align.CENTER)
            cbtn.set_tooltip_text(f"Stage {i + 1} Indicator Color")
            cbtn.connect("notify::rgba", self._on_dpi_color_changed, i)

            dd = Gtk.DropDown.new_from_strings(dpi_labels)
            dd.set_valign(Gtk.Align.CENTER)
            dd.connect("notify::selected", self._on_dpi_value_changed, i)

            sw = Gtk.Switch()
            sw.set_valign(Gtk.Align.CENTER)
            sw.set_tooltip_text("Enable or skip this DPI stage")
            sw.connect("notify::active", self._on_dpi_enabled_changed, i)

            row.add_suffix(cbtn)
            row.add_suffix(dd)
            row.add_suffix(sw)
            grp_dpi.add(row)
            self._dpi_rows.append({"row": row, "radio": radio, "color": cbtn, "dpi": dd, "enabled": sw})

    def _on_rate_toggled(self, btn: Gtk.ToggleButton, hz: int) -> None:
        if self._updating_ui or self.state is None or not btn.get_active():
            return
        self.state.polling_rate = hz
        self._update_status_pills()
        self._mark_dirty(True)

    def _on_dpi_active_toggled(self, btn: Gtk.CheckButton, stage_num: int) -> None:
        if self._updating_ui or self.state is None or not btn.get_active():
            return
        self.state.active_dpi_stage = stage_num
        if not self.state.dpi_stages[stage_num - 1].enabled:
            self.state.dpi_stages[stage_num - 1].enabled = True
            self._updating_ui = True
            self._dpi_rows[stage_num - 1]["enabled"].set_active(True)
            self._updating_ui = False
        self._updating_ui = True
        self._solid_color_btn.set_rgba(rgb_to_rgba(self.state.dpi_stages[stage_num - 1].color))
        self._updating_ui = False
        self._update_status_pills()
        self._mark_dirty(True)

    def _on_dpi_value_changed(self, dd: Gtk.DropDown, _pspec, idx: int) -> None:
        if self._updating_ui or self.state is None:
            return
        self.state.dpi_stages[idx].dpi = DPI_VALUES[1 + dd.get_selected()]
        self._update_status_pills()
        self._mark_dirty(True)

    def _on_dpi_enabled_changed(self, sw: Gtk.Switch, _pspec, idx: int) -> None:
        if self._updating_ui or self.state is None:
            return
        new_en = sw.get_active()
        if not new_en and sum(1 for s in self.state.dpi_stages if s.enabled) <= 1:
            self._updating_ui = True
            sw.set_active(True)
            self._updating_ui = False
            self._toast("At least one DPI stage must stay enabled.")
            return
        self.state.dpi_stages[idx].enabled = new_en
        self._mark_dirty(True)

    def _on_dpi_color_changed(self, cbtn: Gtk.ColorDialogButton, _pspec, idx: int) -> None:
        if self._updating_ui or self.state is None:
            return
        rgb = rgba_to_rgb(cbtn.get_rgba())
        self.state.dpi_stages[idx].color = rgb
        if self.state.active_dpi_stage == idx + 1:
            self._updating_ui = True
            self._solid_color_btn.set_rgba(rgb_to_rgba(rgb))
            self._updating_ui = False
        self._mark_dirty(True)

    # ------------------------------------------------------------------
    # TAB 3: BUTTONS & HOTKEYS
    # ------------------------------------------------------------------
    def _build_buttons_tab(self) -> None:
        page = Adw.PreferencesPage()
        self._view_stack.add_titled_with_icon(page, "buttons", "Buttons & Hotkeys", "input-keyboard-symbolic")

        grp_prof = Adw.PreferencesGroup(
            title="Onboard Hardware Profiles",
            description="Your mouse stores 3 independent button profiles onboard. Edit any profile and choose which one is active.",
        )
        page.add(grp_prof)

        prof_row = Adw.ActionRow(title="Editing Profile")
        prof_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        prof_box.add_css_class("linked")
        prof_box.set_valign(Gtk.Align.CENTER)
        self._prof_btns: dict[int, Gtk.ToggleButton] = {}
        first_p: Gtk.ToggleButton | None = None
        for p in (1, 2, 3):
            tb = Gtk.ToggleButton(label=f"Profile {p}")
            if first_p is None:
                first_p = tb
            else:
                tb.set_group(first_p)
            tb.connect("toggled", self._on_profile_tab_toggled, p)
            prof_box.append(tb)
            self._prof_btns[p] = tb
        prof_row.add_suffix(prof_box)
        grp_prof.add(prof_row)

        self._active_prof_row = Adw.ActionRow(
            title="Active Profile on Mouse",
            subtitle="Switch which of the 3 onboard profiles is currently running",
        )
        self._set_active_prof_btn = Gtk.Button(label="Use This Profile")
        self._set_active_prof_btn.set_valign(Gtk.Align.CENTER)
        self._set_active_prof_btn.connect("clicked", self._on_set_active_profile)
        self._active_prof_row.add_suffix(self._set_active_prof_btn)

        reset_prof_btn = Gtk.Button(label="Reset Profile to Standard Mouse")
        reset_prof_btn.set_valign(Gtk.Align.CENTER)
        reset_prof_btn.connect("clicked", self._on_reset_profile_standard)
        self._active_prof_row.add_suffix(reset_prof_btn)
        grp_prof.add(self._active_prof_row)

        grp_btns = Adw.PreferencesGroup(
            title="Remappable Button Slots (1 – 10)",
            description="Click any button to bind a Mouse Click, Keyboard Hotkey combo (with live key capture), Onboard Macro, or Hardware Toggle.",
        )
        page.add(grp_btns)

        self._action_types = [
            ("mouse", "Mouse Button"),
            ("key", "Keyboard Hotkey"),
            ("macro", "Onboard Macro"),
            ("dpi_switch", "DPI Switch"),
            ("mode_switch", "Profile / Mode Switch"),
            ("hw_fn1", "Hardware Fn 1 (0x4x 0x20)"),
            ("hw_fn2", "Hardware Fn 2 (0x4x 0x40)"),
            ("disabled", "Disabled"),
            ("raw", "Raw Hex (4 bytes)"),
        ]
        self._mouse_btn_list = list(MOUSE_BUTTON_CODES.items())
        self._btn_widgets: list[dict[str, object]] = []

        for slot in range(1, 11):
            exp = Adw.ExpanderRow(title=BUTTON_SLOT_LABELS[slot], subtitle="—")

            # Row 1: Action Type selector
            type_row = Adw.ComboRow(title="Action Type")
            type_row.set_model(Gtk.StringList.new([lbl for _, lbl in self._action_types]))
            type_row.connect("notify::selected", self._on_button_type_changed, slot)
            exp.add_row(type_row)

            # Row 2a: Mouse button dropdown
            mouse_row = Adw.ComboRow(title="Mouse Button")
            mouse_row.set_model(Gtk.StringList.new([lbl for _, lbl in self._mouse_btn_list]))
            mouse_row.connect("notify::selected", self._on_button_detail_changed, slot)
            exp.add_row(mouse_row)

            # Row 2b: Keyboard hotkey controls (modifiers + key + live capture)
            key_row = Adw.ActionRow(title="Hotkey Binding")
            key_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            key_box.set_valign(Gtk.Align.CENTER)

            mod_btns: dict[int, Gtk.ToggleButton] = {}
            for bit, mname in [(0x01, "Ctrl"), (0x02, "Shift"), (0x04, "Alt"), (0x08, "Super")]:
                mb = Gtk.ToggleButton(label=mname)
                mb.connect("toggled", self._on_button_detail_changed, slot)
                key_box.append(mb)
                mod_btns[bit] = mb

            key_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in SORTED_HID_KEYS])
            key_dd.connect("notify::selected", self._on_button_detail_changed, slot)
            key_box.append(key_dd)

            cap_btn = Gtk.Button(label="Capture…")
            cap_btn.add_css_class("suggested-action")
            cap_btn.connect("clicked", self._on_capture_button_hotkey, slot)
            key_box.append(cap_btn)

            key_row.add_suffix(key_box)
            exp.add_row(key_row)

            # Row 2c: Macro selector
            macro_row = Adw.ActionRow(title="Onboard Macro")
            mac_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            mac_box.set_valign(Gtk.Align.CENTER)

            mac_id_dd = Gtk.DropDown.new_from_strings([f"Macro #{m}" for m in range(1, 10)])
            mac_id_dd.connect("notify::selected", self._on_button_detail_changed, slot)
            mac_box.append(mac_id_dd)

            mac_mode_dd = Gtk.DropDown.new_from_strings(["Once / Repeat", "Hold Until Released", "Toggle"])
            mac_mode_dd.connect("notify::selected", self._on_button_detail_changed, slot)
            mac_box.append(mac_mode_dd)

            mac_rep = Gtk.SpinButton.new_with_range(0, 255, 1)
            mac_rep.set_tooltip_text("Repeat count (0 or 1 = play once)")
            mac_rep.connect("value-changed", self._on_button_detail_changed, slot)
            mac_box.append(mac_rep)

            macro_row.add_suffix(mac_box)
            exp.add_row(macro_row)

            # Row 2d: Raw hex entry
            raw_row = Adw.EntryRow(title="Raw 4 Bytes (hex, e.g. 64 00 09 00)")
            raw_row.connect("changed", self._on_button_raw_changed, slot)
            exp.add_row(raw_row)

            grp_btns.add(exp)
            self._btn_widgets.append({
                "exp": exp,
                "type_row": type_row,
                "mouse_row": mouse_row,
                "key_row": key_row,
                "mod_btns": mod_btns,
                "key_dd": key_dd,
                "macro_row": macro_row,
                "mac_id_dd": mac_id_dd,
                "mac_mode_dd": mac_mode_dd,
                "mac_rep": mac_rep,
                "raw_row": raw_row,
            })

    def _on_profile_tab_toggled(self, btn: Gtk.ToggleButton, prof: int) -> None:
        if self._updating_ui or self.state is None or not btn.get_active():
            return
        self._editing_profile = prof
        self._populate_buttons_for_profile()

    def _on_set_active_profile(self, *_args) -> None:
        if self.state is None:
            return
        self.state.active_profile = self._editing_profile
        self._populate_buttons_for_profile()
        self._update_status_pills()
        self._mark_dirty(True)
        self._toast(f"Profile {self._editing_profile} selected — click Apply to Mouse")

    def _on_reset_profile_standard(self, *_args) -> None:
        if self.state is None:
            return
        p = self._editing_profile
        self.state.profiles[p] = [
            ButtonBinding.make_mouse(1, 0xF0),
            ButtonBinding.make_mouse(2, 0xF1),
            ButtonBinding.make_mouse(3, 0xF2),
            ButtonBinding.make_mouse(4, 0xF3),
            ButtonBinding.make_mouse(5, 0xF4),
            ButtonBinding.make_dpi_switch(6),
            ButtonBinding.make_dpi_switch(7),
            ButtonBinding.make_hw_fn1(8),
            ButtonBinding.make_hw_fn2(9),
            ButtonBinding.make_mode_switch(10),
        ]
        self._populate_buttons_for_profile()
        self._mark_dirty(True)
        self._toast(f"Reset Profile {p} to standard defaults — click Apply to Mouse")

    def _update_button_subrows_visibility(self, slot: int) -> None:
        w = self._btn_widgets[slot - 1]
        kind = self._action_types[w["type_row"].get_selected()][0]
        w["mouse_row"].set_visible(kind == "mouse")
        w["key_row"].set_visible(kind == "key")
        w["macro_row"].set_visible(kind == "macro")
        w["raw_row"].set_visible(kind == "raw")

    def _populate_buttons_for_profile(self) -> None:
        if self.state is None:
            return
        self._updating_ui = True
        try:
            p = self._editing_profile
            is_act = (p == self.state.active_profile)
            self._active_prof_row.set_subtitle(
                f"Currently active on mouse: Profile {self.state.active_profile}"
                + (" (viewing active)" if is_act else f" (viewing Profile {p})")
            )
            self._set_active_prof_btn.set_sensitive(not is_act)
            self._set_active_prof_btn.set_label("Active" if is_act else f"Activate Profile {p}")

            type_keys = [k for k, _ in self._action_types]
            mouse_codes = [c for c, _ in self._mouse_btn_list]
            hid_codes = [c for c, _ in SORTED_HID_KEYS]

            for b in self.state.profiles[p]:
                w = self._btn_widgets[b.slot - 1]
                w["exp"].set_subtitle(b.describe())
                kind = b.kind
                w["type_row"].set_selected(type_keys.index(kind) if kind in type_keys else type_keys.index("raw"))

                if kind == "mouse":
                    w["mouse_row"].set_selected(mouse_codes.index(b.raw[1]))
                elif kind == "key":
                    for bit, mb in w["mod_btns"].items():
                        mb.set_active(bool(b.raw[1] & bit))
                    if b.raw[2] in hid_codes:
                        w["key_dd"].set_selected(hid_codes.index(b.raw[2]))
                elif kind == "macro":
                    mid = max(1, min(9, b.raw[1] & 0x0F))
                    mode = max(1, min(3, (b.raw[1] >> 4) & 0x0F))
                    w["mac_id_dd"].set_selected(mid - 1)
                    w["mac_mode_dd"].set_selected(mode - 1)
                    w["mac_rep"].set_value(b.raw[2])
                w["raw_row"].set_text(b.raw.hex(" ").upper())
                self._update_button_subrows_visibility(b.slot)
        finally:
            self._updating_ui = False

    def _commit_button_widget_to_state(self, slot: int) -> None:
        if self.state is None:
            return
        w = self._btn_widgets[slot - 1]
        kind = self._action_types[w["type_row"].get_selected()][0]
        if kind == "mouse":
            code = self._mouse_btn_list[w["mouse_row"].get_selected()][0]
            binding = ButtonBinding.make_mouse(slot, code)
        elif kind == "key":
            mods = 0
            for bit, mb in w["mod_btns"].items():
                if mb.get_active():
                    mods |= bit
            hid_code = SORTED_HID_KEYS[w["key_dd"].get_selected()][0]
            binding = ButtonBinding.make_key(slot, mods, hid_code)
        elif kind == "macro":
            mid = w["mac_id_dd"].get_selected() + 1
            mode = w["mac_mode_dd"].get_selected() + 1
            rep = int(w["mac_rep"].get_value())
            binding = ButtonBinding.make_macro(slot, mid, mode, rep)
        elif kind == "dpi_switch":
            binding = ButtonBinding.make_dpi_switch(slot)
        elif kind == "mode_switch":
            binding = ButtonBinding.make_mode_switch(slot)
        elif kind == "hw_fn1":
            binding = ButtonBinding.make_hw_fn1(slot)
        elif kind == "hw_fn2":
            binding = ButtonBinding.make_hw_fn2(slot)
        elif kind == "disabled":
            binding = ButtonBinding.make_disabled(slot)
        else:
            tokens = w["raw_row"].get_text().replace(",", " ").split()
            if len(tokens) != 4:
                return
            try:
                raw_b = bytes(int(t, 16) for t in tokens)
            except ValueError:
                return
            binding = ButtonBinding.make_raw(slot, raw_b)

        self.state.profiles[self._editing_profile][slot - 1] = binding
        w["exp"].set_subtitle(binding.describe())
        self._updating_ui = True
        if kind != "raw":
            w["raw_row"].set_text(binding.raw.hex(" ").upper())
        self._updating_ui = False
        self._mark_dirty(True)

    def _on_button_type_changed(self, _row, _pspec, slot: int) -> None:
        if self._updating_ui or self.state is None:
            return
        self._update_button_subrows_visibility(slot)
        self._commit_button_widget_to_state(slot)

    def _on_button_detail_changed(self, *_args) -> None:
        if self._updating_ui or self.state is None:
            return
        slot = _args[-1]
        self._commit_button_widget_to_state(slot)

    def _on_button_raw_changed(self, _row, slot: int) -> None:
        if self._updating_ui or self.state is None:
            return
        self._commit_button_widget_to_state(slot)

    def _on_capture_button_hotkey(self, _btn, slot: int) -> None:
        def on_captured(mods: int, hid: int) -> None:
            hid_codes = [c for c, _ in SORTED_HID_KEYS]
            if hid not in hid_codes:
                self._toast(f"Captured key 0x{hid:02X} is not in standard HID list.")
                return
            w = self._btn_widgets[slot - 1]
            self._updating_ui = True
            for bit, mb in w["mod_btns"].items():
                mb.set_active(bool(mods & bit))
            w["key_dd"].set_selected(hid_codes.index(hid))
            self._updating_ui = False
            self._commit_button_widget_to_state(slot)
            self._toast(f"Slot {slot} set to {format_hotkey(mods, hid)}")

        dlg = KeyCaptureDialog(self, on_captured, allow_mods=True)
        dlg.present()

    # ------------------------------------------------------------------
    # TAB 4: ONBOARD MACROS
    # ------------------------------------------------------------------
    def _build_macros_tab(self) -> None:
        page = Adw.PreferencesPage()
        self._view_stack.add_titled_with_icon(page, "macros", "Onboard Macros", "media-playlist-repeat-symbolic")

        grp_sel = Adw.PreferencesGroup(
            title="Onboard Hardware Macro Editor",
            description="Macros run directly from the mouse microcontroller (no background daemon needed). Assign a macro to any button in the Buttons tab.",
        )
        page.add(grp_sel)

        slot_row = Adw.ActionRow(title="Macro Slot")
        self._macro_slot_dd = Gtk.DropDown.new_from_strings([f"Macro #{m}" for m in range(1, 10)])
        self._macro_slot_dd.set_valign(Gtk.Align.CENTER)
        self._macro_slot_dd.connect("notify::selected", self._on_macro_slot_changed)
        slot_row.add_suffix(self._macro_slot_dd)

        clr_btn = Gtk.Button(label="Clear Macro")
        clr_btn.add_css_class("destructive-action")
        clr_btn.set_valign(Gtk.Align.CENTER)
        clr_btn.connect("clicked", self._on_macro_clear)
        slot_row.add_suffix(clr_btn)
        grp_sel.add(slot_row)

        add_row = Adw.ActionRow(title="Add Step", subtitle="Pick a key/click, hold duration (ms), and delay after release (ms)")
        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_box.set_valign(Gtk.Align.CENTER)

        self._mac_code_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in SORTED_MACRO_CODES])
        add_box.append(self._mac_code_dd)

        cap_m_btn = Gtk.Button(label="Capture Key…")
        cap_m_btn.connect("clicked", self._on_macro_capture_key)
        add_box.append(cap_m_btn)

        self._mac_hold_spin = Gtk.SpinButton.new_with_range(1, 127, 1)
        self._mac_hold_spin.set_value(15)
        self._mac_hold_spin.set_tooltip_text("Key hold duration (1–127 ms)")
        add_box.append(self._mac_hold_spin)

        self._mac_delay_spin = Gtk.SpinButton.new_with_range(1, 127, 1)
        self._mac_delay_spin.set_value(20)
        self._mac_delay_spin.set_tooltip_text("Wait time after key release (1–127 ms)")
        add_box.append(self._mac_delay_spin)

        add_step_btn = Gtk.Button(label="Add")
        add_step_btn.add_css_class("suggested-action")
        add_step_btn.connect("clicked", self._on_macro_add_step)
        add_box.append(add_step_btn)

        add_row.add_suffix(add_box)
        grp_sel.add(add_row)

        self._macro_steps_grp = Adw.PreferencesGroup(title="Macro Steps")
        page.add(self._macro_steps_grp)
        self._macro_step_rows: list[Gtk.Widget] = []

    def _on_macro_slot_changed(self, dd: Gtk.DropDown, _pspec) -> None:
        self._editing_macro_id = dd.get_selected() + 1
        self._refresh_macro_steps_ui()

    def _on_macro_capture_key(self, *_args) -> None:
        def on_captured(_mods: int, hid: int) -> None:
            codes = [c for c, _ in SORTED_MACRO_CODES]
            if hid in codes:
                self._mac_code_dd.set_selected(codes.index(hid))
                self._toast(f"Selected key: {MACRO_CODE_NAMES.get(hid, hex(hid))}")

        KeyCaptureDialog(self, on_captured, allow_mods=False).present()

    def _on_macro_add_step(self, *_args) -> None:
        if self.state is None:
            return
        code = SORTED_MACRO_CODES[self._mac_code_dd.get_selected()][0]
        hold = int(self._mac_hold_spin.get_value())
        delay = int(self._mac_delay_spin.get_value())
        mid = self._editing_macro_id
        macro = self.state.macros.setdefault(mid, OnboardMacro(macro_id=mid))
        macro.steps.append(MacroStep(code=code, hold_ms=hold, delay_ms=delay))
        self._refresh_macro_steps_ui()
        self._mark_dirty(True)

    def _on_macro_clear(self, *_args) -> None:
        if self.state is None:
            return
        self.state.macros.pop(self._editing_macro_id, None)
        self._refresh_macro_steps_ui()
        self._mark_dirty(True)

    def _on_macro_step_move(self, _btn, idx: int, delta: int) -> None:
        if self.state is None:
            return
        macro = self.state.macros.get(self._editing_macro_id)
        if not macro:
            return
        new_idx = idx + delta
        if 0 <= new_idx < len(macro.steps):
            macro.steps[idx], macro.steps[new_idx] = macro.steps[new_idx], macro.steps[idx]
            self._refresh_macro_steps_ui()
            self._mark_dirty(True)

    def _on_macro_step_delete(self, _btn, idx: int) -> None:
        if self.state is None:
            return
        macro = self.state.macros.get(self._editing_macro_id)
        if not macro:
            return
        macro.steps.pop(idx)
        if not macro.steps:
            self.state.macros.pop(self._editing_macro_id, None)
        self._refresh_macro_steps_ui()
        self._mark_dirty(True)

    def _refresh_macro_steps_ui(self) -> None:
        for r in self._macro_step_rows:
            self._macro_steps_grp.remove(r)
        self._macro_step_rows.clear()

        if self.state is None:
            return

        macro = self.state.macros.get(self._editing_macro_id)
        steps = macro.steps if macro else []
        est_bytes = sum(3 + max(0, len(m.steps) * 4 - 1) for m in self.state.macros.values() if m.steps)
        self._macro_steps_grp.set_description(
            f"Macro #{self._editing_macro_id}: {len(steps)} step(s)   •   Onboard macro memory used: ~{est_bytes} / 254 bytes"
        )

        if not steps:
            empty = Adw.ActionRow(
                title="No steps in this macro",
                subtitle="Use 'Add Step' above to record keyboard or mouse actions.",
            )
            self._macro_steps_grp.add(empty)
            self._macro_step_rows.append(empty)
            return

        for idx, step in enumerate(steps):
            name = MACRO_CODE_NAMES.get(step.code, f"0x{step.code:02X}")
            sub = f"Hold {step.hold_ms} ms" + (f" → Wait {step.delay_ms} ms" if idx < len(steps) - 1 else " (end)")
            row = Adw.ActionRow(title=f"{idx + 1}.  {name}", subtitle=sub)

            up_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
            up_btn.set_valign(Gtk.Align.CENTER)
            up_btn.set_sensitive(idx > 0)
            up_btn.connect("clicked", self._on_macro_step_move, idx, -1)

            dn_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
            dn_btn.set_valign(Gtk.Align.CENTER)
            dn_btn.set_sensitive(idx < len(steps) - 1)
            dn_btn.connect("clicked", self._on_macro_step_move, idx, 1)

            del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            del_btn.set_valign(Gtk.Align.CENTER)
            del_btn.add_css_class("flat")
            del_btn.connect("clicked", self._on_macro_step_delete, idx)

            row.add_suffix(up_btn)
            row.add_suffix(dn_btn)
            row.add_suffix(del_btn)
            self._macro_steps_grp.add(row)
            self._macro_step_rows.append(row)

    # ------------------------------------------------------------------
    # DEVICE I/O & STATE SYNC
    # ------------------------------------------------------------------
    def _update_status_pills(self) -> None:
        if self.state is None:
            return
        self._pill_profile.set_label(f"Profile {self.state.active_profile}")
        act_dpi = self.state.dpi_stages[self.state.active_dpi_stage - 1].dpi
        self._pill_dpi.set_label(f"Stage {self.state.active_dpi_stage}: {act_dpi} DPI")
        self._pill_rate.set_label(f"{self.state.polling_rate} Hz")

    def _populate_all_ui(self) -> None:
        if self.state is None:
            return
        self._updating_ui = True
        try:
            st = self.state
            led = st.led

            # Lighting tab
            if led.effect == LED_EFFECT_STEADY and led.steady_brightness == 0:
                self._led_effect_row.set_selected(0)
            elif led.effect == LED_EFFECT_STEADY:
                self._led_effect_row.set_selected(1)
            elif led.effect == LED_EFFECT_BREATH:
                self._led_effect_row.set_selected(2)
            else:
                self._led_effect_row.set_selected(3)

            self._brightness_row.set_value(led.steady_brightness)
            self._breath_speed_row.set_value(led.breath_speed)
            self._neon_speed_row.set_value(led.neon_speed)

            self._trans_row.set_selected(led.transition)
            self._blink_freq_row.set_value(led.blink_frequency)
            self._blink_times_row.set_value(led.blink_times)
            self._steady_time_row.set_value(led.steady_time)

            self._solid_color_btn.set_rgba(rgb_to_rgba(st.dpi_stages[st.active_dpi_stage - 1].color))
            for idx, rgb in enumerate(led.neon_palette[:7]):
                self._neon_color_btns[idx].set_rgba(rgb_to_rgba(rgb))
            self._update_led_widget_visibility()

            # DPI & Polling tab
            if st.polling_rate in self._rate_btns:
                self._rate_btns[st.polling_rate].set_active(True)
            for idx, stage in enumerate(st.dpi_stages[:5]):
                r = self._dpi_rows[idx]
                r["radio"].set_active(st.active_dpi_stage == idx + 1)
                r["enabled"].set_active(stage.enabled)
                r["dpi"].set_selected(max(0, stage.dpi_index - 1))
                r["color"].set_rgba(rgb_to_rgba(stage.color))

            # Buttons tab
            self._editing_profile = st.active_profile
            self._prof_btns[self._editing_profile].set_active(True)
        finally:
            self._updating_ui = False

        self._populate_buttons_for_profile()
        self._refresh_macro_steps_ui()
        self._update_status_pills()
        self._mark_dirty(False)

    def _reload_from_mouse(self) -> bool:
        self._apply_btn.set_sensitive(False)
        self._dev_label.set_label("Reading onboard memory…")

        def worker() -> None:
            try:
                mouse = SinowealthT7Mouse()
                state = mouse.read_state()
                GLib.idle_add(self._on_loaded, mouse, state, None)
            except Exception as exc:
                GLib.idle_add(self._on_loaded, None, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()
        return False

    def _on_loaded(self, mouse: SinowealthT7Mouse | None, state: MouseState | None, err: str | None) -> bool:
        if err or mouse is None or state is None:
            self._dev_label.set_label(f"Disconnected: {err}")
            self._apply_btn.set_sensitive(False)
            self._toast(f"Could not open mouse: {err}", timeout=5)
            return False
        self.mouse = mouse
        self.state = state
        self._dev_label.set_label(f"Connected: SINOWEALTH Game Mouse (258a:1007) on {mouse.path}")
        self._apply_btn.set_sensitive(True)
        self._populate_all_ui()
        return False

    def _apply_to_mouse(self) -> None:
        if self.mouse is None or self.state is None:
            return
        self._apply_btn.set_sensitive(False)
        snapshot = self.state.clone()

        def worker() -> None:
            try:
                self.mouse.write_state(snapshot, write_config=True, write_buttons=True)
                verified = self.mouse.read_state()
                GLib.idle_add(self._on_applied, verified, None)
            except Exception as exc:
                GLib.idle_add(self._on_applied, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_applied(self, verified: MouseState | None, err: str | None) -> bool:
        self._apply_btn.set_sensitive(True)
        if err or verified is None:
            self._toast(f"Write failed: {err}", timeout=5)
            return False
        self.state = verified
        self._populate_all_ui()
        self._toast("Settings saved to mouse onboard memory!")
        return False

    # ------------------------------------------------------------------
    # BACKUP / RESTORE MENU ACTIONS
    # ------------------------------------------------------------------
    def _on_export_backup(self, *_args) -> None:
        if self.state is None:
            return
        dlg = Gtk.FileDialog(title="Export Mouse Backup JSON", initial_name="sinowealth-mouse-backup.json")
        dlg.save(self, None, self._on_export_done)

    def _on_export_done(self, dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.save_finish(res)
            if gfile and self.state:
                Path(gfile.get_path()).write_text(json.dumps(self.state.to_backup_dict(), indent=2))
                self._toast(f"Exported backup to {Path(gfile.get_path()).name}")
        except GLib.Error:
            pass

    def _on_import_backup(self, *_args) -> None:
        if self.mouse is None:
            return
        dlg = Gtk.FileDialog(title="Import Mouse Backup JSON")
        dlg.open(self, None, self._on_import_done)

    def _on_import_done(self, dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.open_finish(res)
            if gfile and self.mouse:
                path = Path(gfile.get_path())
                state = self.mouse.restore_from_file(path)
                self.state = state
                self._populate_all_ui()
                self._toast(f"Restored backup from {path.name}")
        except Exception as exc:
            if not isinstance(exc, GLib.Error):
                self._toast(f"Restore failed: {exc}", timeout=5)

    def _on_restore_factory(self, *_args) -> None:
        if self.mouse is None:
            return
        if not FACTORY_BACKUP_PATH.exists():
            self._toast("No factory backup found yet.")
            return
        try:
            self.state = self.mouse.restore_from_file(FACTORY_BACKUP_PATH)
            self._populate_all_ui()
            self._toast("Restored original factory backup!")
        except Exception as exc:
            self._toast(f"Factory restore failed: {exc}", timeout=5)


class MouseStudioApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self) -> None:
        css = Gtk.CssProvider()
        css.load_from_string(APP_CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        win = self.props.active_window
        if not win:
            win = MouseStudioWindow(self)
        win.present()


def main() -> int:
    app = MouseStudioApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
