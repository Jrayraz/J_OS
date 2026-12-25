#!/usr/bin/python3
"""J_OS terminal: borderless VTE window pinned over the NODE:// card.

The extension positions/sizes this window; it must therefore be resizable
(a non-resizable GTK4 window has a fixed size mutter cannot change).
Honors live J_OS desktop theme colors from GSettings.
"""
import os
import sys

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Vte', '3.91')
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte

APP_ID = 'org.jos.Terminal'
EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'


def load_theme_settings():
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


def rgba(spec, fallback='#55e6ff'):
    c = Gdk.RGBA()
    if not c.parse(str(spec or '')):
        c.parse(fallback)
    return c


def _solid_rgba(spec, fallback='#050f17'):
    c = rgba(spec, fallback)
    c.alpha = 1.0
    return c


def _solid_css(spec, fallback='#050f17'):
    c = _solid_rgba(spec, fallback)
    return f'rgb({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)})'


def _alpha_css(spec, alpha, fallback):
    c = rgba(spec, fallback)
    return f'rgba({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)}, {alpha:.2f})'


PALETTE = [rgba(c) for c in (
    '#0b1a24', '#ff6b7a', '#7ef0a3', '#ffd37a', '#55a8ff', '#c792ea', '#55e6ff', '#cfe9ef',
    '#355466', '#ff8f9b', '#a4f7bf', '#ffe2a3', '#86c1ff', '#dcb2f2', '#8af0ff', '#ffffff',
)]


def build_css(settings):
    bg = _solid_css(settings.get_string('theme-widget-bg') if settings else '#050f17')
    accent = (settings.get_string('theme-accent-color') if settings else '') or '#55e6ff'
    text = (settings.get_string('theme-text-color') if settings else '') or '#e7fbff'
    border = _alpha_css(accent, 0.28, '#55e6ff')
    btn_bg = _alpha_css(accent, 0.14, '#55e6ff')
    btn_fg = _alpha_css(text, 0.78, '#e7fbff')
    return f"""
window.jos {{ background: {bg}; }}
.jos-tabs {{ padding: 7px 10px; background: {bg}; border-bottom: 1px solid {border}; }}
.jos-tabs button {{ min-height: 0; padding: 4px 12px; border-radius: 8px; font-weight: 800; font-size: 11px;
                   color: {btn_fg}; background: {btn_bg}; border: none; box-shadow: none; }}
.jos-tabs button.active {{ color: #061016; background: {accent}; }}
.jos-title {{ color: {accent}; font-weight: 800; font-size: 12px; letter-spacing: 1px; }}
""".encode('utf-8')


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None
        self.term = None
        self._child_exited_id = 0
        self.settings = load_theme_settings()
        self.provider = None

    def _apply_theme(self, *_):
        if self.provider:
            self.provider.load_from_data(build_css(self.settings))
        if self.term:
            bg = _solid_rgba(self.settings.get_string('theme-widget-bg') if self.settings else '#050f17', '#050f17')
            fg = rgba(self.settings.get_string('theme-text-color') if self.settings else '#e7fbff', '#e7fbff')
            cur = rgba(self.settings.get_string('theme-accent-color') if self.settings else '#55e6ff', '#55e6ff')
            self.term.set_colors(fg, bg, PALETTE)
            self.term.set_color_cursor(cur)

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.provider = Gtk.CssProvider()
        self._apply_theme()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        if self.settings:
            for k in ('theme-widget-bg', 'theme-accent-color', 'theme-text-color'):
                self.settings.connect(f'changed::{k}', self._apply_theme)

    def do_activate(self):
        if self.win:  # second launch: just show the existing window
            self.win.present()
            return
        self.win = Gtk.ApplicationWindow(application=self, title='J_OS TERM')
        self.win.add_css_class('jos')
        self.win.set_default_size(700, 330)
        self.win.set_decorated(False)
        self.win.connect('close-request', self._on_close)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        tabs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        tabs.add_css_class('jos-tabs')
        title = Gtk.Label(label='NODE://', xalign=0, hexpand=True)
        title.add_css_class('jos-title')
        log = Gtk.Button(label='LOG')
        log.connect('clicked', lambda _b: self.win.minimize())
        term = Gtk.Button(label='TERM')
        term.add_css_class('active')
        tabs.append(title)
        tabs.append(log)
        tabs.append(term)

        self.term = Vte.Terminal(hexpand=True, vexpand=True)
        self.term.set_scrollback_lines(10000)
        self.term.set_cursor_blink_mode(Vte.CursorBlinkMode.ON)
        self.term.set_font(Pango.FontDescription.from_string('Monospace 11'))
        self._apply_theme()
        self._child_exited_id = self.term.connect('child-exited', self._on_child_exited)

        root.append(tabs)
        root.append(self.term)
        self.win.set_child(root)

        shell = os.environ.get('SHELL', '/bin/bash')
        if not (shell and os.path.isfile(shell) and os.access(shell, os.X_OK)):
            shell = '/bin/bash'
        self.term.spawn_async(Vte.PtyFlags.DEFAULT, os.path.expanduser('~'), [shell], None,
                              GLib.SpawnFlags.DEFAULT, None, None, -1, None, None)
        self.win.present()
        self.term.grab_focus()

    def _on_close(self, *_):
        if self._child_exited_id and getattr(self, 'term', None):
            self.term.disconnect(self._child_exited_id)
            self._child_exited_id = 0
        self.win = None
        self.term = None
        return False

    def _on_child_exited(self, *_):
        if self.win:
            self.win.close()


if __name__ == '__main__':
    sys.exit(App().run(sys.argv))
