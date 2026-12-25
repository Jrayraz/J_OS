#!/usr/bin/python3
"""Shared J_OS live theme helper for Prot04 GTK4/Libadwaita tools."""

import os
import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'


def escape_markup(text):
    s = str(text or '')
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def load_jos_settings():
    try:
        src = Gio.SettingsSchemaSource.new_from_directory(
            SCHEMA_DIR, Gio.SettingsSchemaSource.get_default(), False)
        schema = src.lookup(SCHEMA_ID, True)
        if not schema:
            dflt = Gio.SettingsSchemaSource.get_default()
            schema = dflt.lookup(SCHEMA_ID, True) if dflt else None
        if schema:
            return Gio.Settings.new_full(schema, None, None)
    except Exception:
        pass
    return None


def _parse_rgba(spec, fallback):
    c = Gdk.RGBA()
    if not c.parse(str(spec or '')):
        c.parse(fallback)
    return c


def _solid(spec, fallback):
    c = _parse_rgba(spec, fallback)
    return f'rgb({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)})'


def _alpha(spec, a, fallback):
    c = _parse_rgba(spec, fallback)
    return f'rgba({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)}, {a:.2f})'


def read_palette(settings=None):
    if settings is None:
        settings = load_jos_settings()
    widget_bg = (settings.get_string('theme-widget-bg') if settings else '') or 'rgba(5, 15, 23, 0.90)'
    vitals_bg = (settings.get_string('theme-vitals-bg') if settings else '') or 'rgba(3, 10, 16, 0.96)'
    accent = (settings.get_string('theme-accent-color') if settings else '') or '#55e6ff'
    text = (settings.get_string('theme-text-color') if settings else '') or '#e7fbff'
    return {
        'window_bg': _solid(vitals_bg, '#040c14'),
        'card_bg': _alpha(widget_bg, 0.94, 'rgba(8, 20, 30, 0.94)'),
        'card_bg_solid': _solid(widget_bg, '#071521'),
        'accent': accent,
        'accent_soft': _alpha(accent, 0.16, 'rgba(85, 230, 255, 0.16)'),
        'accent_border': _alpha(accent, 0.38, 'rgba(85, 230, 255, 0.38)'),
        'accent_glow': _alpha(accent, 0.25, 'rgba(85, 230, 255, 0.25)'),
        'text': text,
        'text_muted': _alpha(text, 0.66, 'rgba(231, 251, 255, 0.66)'),
    }


def build_jos_app_css(settings=None):
    p = read_palette(settings)
    return f"""
window.jos-app {{
    background-color: {p['window_bg']};
    color: {p['text']};
}}
.jos-panel {{
    background-color: {p['card_bg']};
    border: 1px solid {p['accent_border']};
    border-radius: 14px;
    padding: 14px;
}}
.jos-title {{
    color: {p['accent']};
    font-weight: 800;
    letter-spacing: 1px;
}}
.jos-big-clock {{
    color: {p['text']};
    font-family: monospace;
    font-size: 46px;
    font-weight: 800;
    letter-spacing: 2px;
}}
entry.jos-big-clock {{
    background-color: transparent;
    border: 1px dashed {p['accent_border']};
    border-radius: 12px;
    padding: 4px 14px;
    min-height: 64px;
}}
entry.jos-big-clock:hover {{
    background-color: {p['accent_soft']};
    border-style: solid;
}}
entry.jos-big-clock:focus-within {{
    background-color: {p['accent_soft']};
    border: 2px solid {p['accent']};
}}
.jos-big-date {{
    color: {p['text_muted']};
    font-size: 15px;
    font-weight: 600;
}}
.jos-mono {{
    font-family: monospace;
}}
.jos-muted {{
    color: {p['text_muted']};
}}
.jos-badge {{
    background-color: {p['accent_soft']};
    border: 1px solid {p['accent_border']};
    border-radius: 999px;
    padding: 3px 10px;
    color: {p['accent']};
    font-size: 11px;
    font-weight: 700;
}}
.jos-accent-btn {{
    background-color: {p['accent']};
    color: #061016;
    font-weight: 800;
}}
.jos-cal-day {{
    min-width: 72px;
    min-height: 60px;
    padding: 6px;
    border-radius: 10px;
    border: 1px solid {p['accent_border']};
    background-color: {p['card_bg']};
}}
.jos-cal-day-today {{
    border: 2px solid {p['accent']};
    background-color: {p['accent_soft']};
}}
.jos-cal-day-selected {{
    border: 2px solid {p['text']};
}}
.jos-cal-day-muted {{
    opacity: 0.45;
}}
.jos-sev-err {{
    color: #ff7b89;
    font-weight: 700;
}}
.jos-sev-warn {{
    color: #ffd37a;
    font-weight: 700;
}}
.jos-sev-ok {{
    color: #5ef2a8;
    font-weight: 700;
}}
""".encode('utf-8')


def install_live_theme(settings=None):
    """Apply J_OS theme CSS to default display and refresh automatically on GSettings changes."""
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    provider = Gtk.CssProvider()
    display = Gdk.Display.get_default()
    if display:
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _reload(*_):
        provider.load_from_data(build_jos_app_css(settings))

    _reload()
    if settings is not None:
        for k in ('theme-vitals-bg', 'theme-widget-bg', 'theme-accent-color', 'theme-text-color'):
            try:
                settings.connect(f'changed::{k}', _reload)
            except Exception:
                pass
    return provider
