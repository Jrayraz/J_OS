#!/usr/bin/python3
"""J_OS scratch editor: borderless text window pinned over the SCRATCH:// card.

Autosaves 300 ms after typing, and always flushes on close / quit so the
last keystrokes are never lost. Esc or CLOSE hides it; Ctrl+S saves now.
Honors live J_OS desktop theme colors from GSettings.
"""
import os
import sys

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk, Gio, GLib, Gtk

APP_ID = 'org.jos.Scratch'
EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'
PATH = os.path.join(GLib.get_user_data_dir(), 'j-os', 'scratch.txt')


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


def _solid_bg(spec, fallback='#050f17'):
    c = Gdk.RGBA()
    if c.parse(str(spec or '')):
        return f'rgb({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)})'
    return fallback


def _rgba_alpha(spec, alpha, fallback):
    c = Gdk.RGBA()
    if c.parse(str(spec or '')):
        return f'rgba({round(c.red * 255)}, {round(c.green * 255)}, {round(c.blue * 255)}, {alpha:.2f})'
    return fallback


def build_css(settings):
    bg = _solid_bg(settings.get_string('theme-widget-bg') if settings else '#050f17')
    accent = (settings.get_string('theme-accent-color') if settings else '') or '#55e6ff'
    text = (settings.get_string('theme-text-color') if settings else '') or '#e7fbff'
    border = _rgba_alpha(accent, 0.28, 'rgba(85, 230, 255, 0.25)')
    muted = _rgba_alpha(text, 0.55, 'rgba(231, 251, 255, 0.50)')
    sel_bg = _rgba_alpha(accent, 0.35, '#16697b')
    return f"""
window.jos {{ background: {bg}; }}
.jos-head {{ padding: 7px 10px; border-bottom: 1px solid {border}; }}
.jos-head label {{ color: {accent}; font-weight: 800; font-size: 12px; letter-spacing: 1px; }}
.jos-head label.status {{ color: {muted}; font-weight: 400; letter-spacing: 0; }}
.jos-head button {{ min-height: 0; padding: 4px 12px; border-radius: 8px; font-weight: 800; font-size: 11px;
                   color: #061016; background: {accent}; border: none; box-shadow: none; }}
textview, textview text {{ background: {bg}; color: {text}; caret-color: {accent}; font-family: monospace; }}
textview text selection {{ background: {sel_bg}; color: #ffffff; }}
""".encode('utf-8')


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None
        self.save_id = 0
        self.settings = load_theme_settings()
        self.provider = None

    def _apply_theme(self, *_):
        if self.provider:
            self.provider.load_from_data(build_css(self.settings))

    def do_startup(self):
        Gtk.Application.do_startup(self)
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        self.provider = Gtk.CssProvider()
        self._apply_theme()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        if self.settings:
            for k in ('theme-widget-bg', 'theme-accent-color', 'theme-text-color'):
                self.settings.connect(f'changed::{k}', self._apply_theme)

    def do_activate(self):
        if self.win:
            self.win.present()
            return
        self.win = Gtk.ApplicationWindow(application=self, title='J_OS SCRATCH')
        self.win.add_css_class('jos')
        self.win.set_default_size(620, 310)
        self.win.set_decorated(False)
        self.win.connect('close-request', self.on_close)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        head.add_css_class('jos-head')
        title = Gtk.Label(label='SCRATCH://', xalign=0)
        self.status = Gtk.Label(label='', xalign=0, hexpand=True)
        self.status.add_css_class('status')
        close = Gtk.Button(label='CLOSE')
        close.connect('clicked', lambda _b: self.hide())
        head.append(title)
        head.append(self.status)
        head.append(close)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        self.view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True,
                                 left_margin=14, right_margin=14, top_margin=12, bottom_margin=12)
        scroll.set_child(self.view)
        root.append(head)
        root.append(scroll)
        self.win.set_child(root)

        try:
            with open(PATH, encoding='utf-8') as f:
                self.view.get_buffer().set_text(f.read())
        except OSError:
            pass
        self.view.get_buffer().connect('changed', self.changed)

        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self.on_key)
        self.win.add_controller(keys)

        self.win.present()
        self.view.grab_focus()

    def on_key(self, _ctl, keyval, _code, state):
        if keyval == Gdk.KEY_Escape:
            self.hide()
            return True
        if keyval in (Gdk.KEY_s, Gdk.KEY_S) and state & Gdk.ModifierType.CONTROL_MASK:
            self.save()
            return True
        return False

    def hide(self):
        self.save()
        if self.win:
            self.win.minimize()

    def changed(self, *_):
        if self.save_id:
            GLib.source_remove(self.save_id)
        self.status.set_label('editing…')
        self.save_id = GLib.timeout_add(300, self.save)

    def save(self):
        if self.save_id:
            GLib.source_remove(self.save_id)
            self.save_id = 0
        if not self.win:
            return GLib.SOURCE_REMOVE
        b = self.view.get_buffer()
        text = b.get_text(b.get_start_iter(), b.get_end_iter(), True)
        tmp = PATH + '.tmp'
        try:
            os.makedirs(os.path.dirname(PATH), exist_ok=True)
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(text)
            os.replace(tmp, PATH)
            self.status.set_label('saved')
        except OSError as exc:
            self.status.set_label(f'save error: {exc.strerror or exc}')
        return GLib.SOURCE_REMOVE

    def on_close(self, *_):
        self.save()
        self.win = None
        return False

    def do_shutdown(self):
        if self.win:
            self.save()
        Gtk.Application.do_shutdown(self)


if __name__ == '__main__':
    sys.exit(App().run(sys.argv))
