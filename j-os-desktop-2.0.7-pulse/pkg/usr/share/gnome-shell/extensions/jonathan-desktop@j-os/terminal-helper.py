#!/usr/bin/python3
"""J_OS terminal: borderless VTE window pinned over the NODE:// card.

The extension positions/sizes this window; it must therefore be resizable
(a non-resizable GTK4 window has a fixed size mutter cannot change).
"""
import os
import sys

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Vte', '3.91')
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte

APP_ID = 'org.jos.Terminal'
CSS = b"""
window.jos { background: #050f17; }
.jos-tabs { padding: 7px 10px; background: #050f17; border-bottom: 1px solid rgba(85,230,255,0.25); }
.jos-tabs button { min-height: 0; padding: 4px 12px; border-radius: 8px; font-weight: 800; font-size: 11px;
                   color: rgba(231,251,255,0.7); background: rgba(85,230,255,0.12); border: none; box-shadow: none; }
.jos-tabs button.active { color: #061016; background: #55e6ff; }
.jos-title { color: #55e6ff; font-weight: 800; font-size: 12px; letter-spacing: 1px; }
"""


def rgba(spec):
    c = Gdk.RGBA()
    c.parse(spec)
    return c


PALETTE = [rgba(c) for c in (
    '#0b1a24', '#ff6b7a', '#7ef0a3', '#ffd37a', '#55a8ff', '#c792ea', '#55e6ff', '#cfe9ef',
    '#355466', '#ff8f9b', '#a4f7bf', '#ffe2a3', '#86c1ff', '#dcb2f2', '#8af0ff', '#ffffff',
)]


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None
        self._child_exited_id = 0

    def do_startup(self):
        Gtk.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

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
        self.term.set_colors(rgba('#e7fbff'), rgba('#050f17'), PALETTE)
        self.term.set_color_cursor(rgba('#55e6ff'))
        self._child_exited_id = self.term.connect('child-exited', self._on_child_exited)

        root.append(tabs)
        root.append(self.term)
        self.win.set_child(root)

        shell = os.environ.get('SHELL', '/bin/bash')
        self.term.spawn_async(Vte.PtyFlags.DEFAULT, os.path.expanduser('~'), [shell], None,
                              GLib.SpawnFlags.DEFAULT, None, None, -1, None, None)
        self.win.present()
        self.term.grab_focus()

    def _on_close(self, *_):
        if self._child_exited_id and getattr(self, 'term', None):
            self.term.disconnect(self._child_exited_id)
            self._child_exited_id = 0
        self.win = None
        return False

    def _on_child_exited(self, *_):
        if self.win:
            self.win.close()


if __name__ == '__main__':
    sys.exit(App().run(sys.argv))
