#!/usr/bin/python3
"""J_OS Desktop Manager — Manage Snapshots & Configure Desktop Theme.

Usage:
  manager-helper.py snapshots   # opens to Manage Desktop Snapshots
  manager-helper.py theme       # opens to Configure Desktop Theme
"""
import datetime
import json
import os
import re
import shutil
import sys

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

APP_ID = 'org.jos.Manager'
EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'
DOCK_SCHEMA = 'org.gnome.shell.extensions.dash-to-dock'
WM_SCHEMA = 'org.gnome.desktop.wm.preferences'
MUTTER_SCHEMA = 'org.gnome.mutter'

DATA_DIR = os.path.join(GLib.get_user_data_dir(), 'j-os')
SNAP_DIR = os.path.join(DATA_DIR, 'snapshots')
BACKUP_DIR = os.path.join(DATA_DIR, 'snapshot-backups')
os.makedirs(SNAP_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

PRESETS = [
    ('J_OS Cyan (Default)', {
        'theme-vitals-bg': 'rgba(3, 10, 16, 0.96)',
        'theme-widget-bg': 'rgba(5, 15, 23, 0.90)',
        'theme-webapp-color': '#55e6ff',
        'theme-text-color': '#e7fbff',
        'theme-accent-color': '#55e6ff',
    }),
    ('Amber Terminal', {
        'theme-vitals-bg': 'rgba(18, 12, 4, 0.96)',
        'theme-widget-bg': 'rgba(22, 15, 6, 0.90)',
        'theme-webapp-color': '#ffb84d',
        'theme-text-color': '#fff4e0',
        'theme-accent-color': '#ffb84d',
    }),
    ('Emerald Matrix', {
        'theme-vitals-bg': 'rgba(4, 16, 10, 0.96)',
        'theme-widget-bg': 'rgba(6, 20, 12, 0.90)',
        'theme-webapp-color': '#4dff9a',
        'theme-text-color': '#e6fff0',
        'theme-accent-color': '#4dff9a',
    }),
    ('Crimson Ops', {
        'theme-vitals-bg': 'rgba(18, 5, 8, 0.96)',
        'theme-widget-bg': 'rgba(22, 7, 11, 0.90)',
        'theme-webapp-color': '#ff5c77',
        'theme-text-color': '#ffebf0',
        'theme-accent-color': '#ff5c77',
    }),
    ('Ultraviolet', {
        'theme-vitals-bg': 'rgba(12, 6, 22, 0.96)',
        'theme-widget-bg': 'rgba(16, 9, 28, 0.90)',
        'theme-webapp-color': '#b47aff',
        'theme-text-color': '#f3eaff',
        'theme-accent-color': '#b47aff',
    }),
]


def load_ext_settings():
    src = Gio.SettingsSchemaSource.new_from_directory(
        SCHEMA_DIR, Gio.SettingsSchemaSource.get_default(), False)
    schema = src.lookup(SCHEMA_ID, True)
    if not schema:
        raise RuntimeError(f'Missing compiled schema in {SCHEMA_DIR}')
    return Gio.Settings.new_full(schema, None, None)


def opt_settings(schema_id):
    src = Gio.SettingsSchemaSource.get_default()
    schema = src.lookup(schema_id, True) if src else None
    return Gio.Settings.new_full(schema, None, None) if schema else None


def escape_markup(text):
    s = str(text or '')
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def sanitize_name(name):
    clean = re.sub(r'[^a-zA-Z0-9._ -]+', '_', (name or '').strip())
    return re.sub(r'\s+', '-', clean).lstrip('.')[:64]


def rgba_to_css(c):
    r, g, b = round(c.red * 255), round(c.green * 255), round(c.blue * 255)
    if c.alpha < 0.995:
        return f'rgba({r}, {g}, {b}, {c.alpha:.2f})'
    return f'#{r:02x}{g:02x}{b:02x}'


def save_snapshot(settings, raw_name):
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    safe = sanitize_name(raw_name) or f'snapshot-{stamp}'
    schema = settings.props.settings_schema
    ext_vals = {k: settings.get_value(k).unpack() for k in schema.list_keys()}

    dock = opt_settings(DOCK_SCHEMA)
    wm = opt_settings(WM_SCHEMA)
    mutter = opt_settings(MUTTER_SCHEMA)

    doc = {
        'formatVersion': 1,
        'name': safe,
        'savedAt': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'extension': ext_vals,
        'dock': {
            'dock-position': dock.get_string('dock-position'),
            'dock-fixed': dock.get_boolean('dock-fixed'),
            'extend-height': dock.get_boolean('extend-height'),
            'dash-max-icon-size': dock.get_int('dash-max-icon-size'),
        } if dock else None,
        'workspaces': {
            'num-workspaces': wm.get_int('num-workspaces') if wm else 4,
            'dynamic-workspaces': mutter.get_boolean('dynamic-workspaces') if mutter else False,
        },
    }
    path = os.path.join(SNAP_DIR, f'{safe}.json')
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(doc, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)
    return safe


def load_snapshot(settings, filename):
    safe_file = os.path.basename(str(filename or ''))
    if not safe_file or not safe_file.endswith('.json'):
        raise ValueError(f'Invalid snapshot filename: {filename}')
    path = os.path.join(SNAP_DIR, safe_file)
    with open(path, encoding='utf-8') as f:
        doc = json.load(f)
    schema = settings.props.settings_schema
    valid = set(schema.list_keys())
    ext_items = [(k, val) for k, val in doc.get('extension', {}).items() if k in valid]
    # Apply master-enabled last inside a batched delay/apply transaction
    ext_items.sort(key=lambda kv: 1 if kv[0] == 'master-enabled' else 0)
    settings.delay()
    try:
        for k, val in ext_items:
            t = schema.get_key(k).get_value_type().dup_string()
            if t == 'b':
                settings.set_boolean(k, bool(val))
            elif t == 'i':
                settings.set_int(k, int(val))
            elif t == 's':
                settings.set_string(k, str(val))
    finally:
        settings.apply()
    if doc.get('dock'):
        dock = opt_settings(DOCK_SCHEMA)
        if dock:
            dock.delay()
            try:
                for k, fn in [
                    ('dock-position', dock.set_string),
                    ('dock-fixed', dock.set_boolean),
                    ('extend-height', dock.set_boolean),
                    ('dash-max-icon-size', dock.set_int),
                ]:
                    if k in doc['dock']:
                        fn(k, doc['dock'][k])
            finally:
                dock.apply()
    if doc.get('workspaces'):
        wm = opt_settings(WM_SCHEMA)
        mutter = opt_settings(MUTTER_SCHEMA)
        if mutter and 'dynamic-workspaces' in doc['workspaces']:
            mutter.set_boolean('dynamic-workspaces', bool(doc['workspaces']['dynamic-workspaces']))
        if wm and 'num-workspaces' in doc['workspaces']:
            wm.set_int('num-workspaces', int(doc['workspaces']['num-workspaces']))


def list_snapshots():
    out = []
    for fname in os.listdir(SNAP_DIR):
        if not fname.endswith('.json'):
            continue
        full = os.path.join(SNAP_DIR, fname)
        try:
            with open(full, encoding='utf-8') as f:
                doc = json.load(f)
            out.append({
                'name': doc.get('name') or fname[:-5],
                'file': fname,
                'savedAt': doc.get('savedAt', ''),
            })
        except Exception:
            continue
    out.sort(key=lambda x: (x['savedAt'], x['name']), reverse=True)
    return out


class ManagerApp(Adw.Application):
    def __init__(self, initial_tab):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.initial_tab = initial_tab
        self.win = None
        self.stack = None
        self.settings = load_ext_settings()
        self.color_buttons = {}
        self._syncing_colors = False

    def do_command_line(self, command_line):
        args = command_line.get_arguments()
        if len(args) > 1 and args[1] in ('snapshots', 'theme'):
            self.initial_tab = args[1]
        self.activate()
        return 0

    def do_activate(self):
        if self.win:
            self._refresh_snapshots()
            self._sync_color_buttons()
            if self.stack:
                self.stack.set_visible_child_name(self.initial_tab)
            self.win.present()
            return

        self.win = Adw.ApplicationWindow(application=self, title='J_OS Desktop Manager')
        self.win.set_default_size(640, 560)
        self.win.connect('close-request', self._on_window_close)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        toolbar_view.add_top_bar(header)

        snap_page = self._build_snapshots_page()
        theme_page = self._build_theme_page()
        self.stack.add_titled_with_icon(snap_page, 'snapshots', 'Snapshots', 'document-save-symbolic')
        self.stack.add_titled_with_icon(theme_page, 'theme', 'Theme', 'applications-graphics-symbolic')
        self.stack.set_visible_child_name(self.initial_tab)

        toolbar_view.set_content(self.stack)
        self.toast_overlay.set_child(toolbar_view)
        self.win.set_content(self.toast_overlay)
        self.win.present()

    def _on_window_close(self, *_):
        self.win = None
        self.stack = None
        return False

    def toast(self, msg):
        self.toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))

    # ---- Snapshots page ----

    def _build_snapshots_page(self):
        page = Adw.PreferencesPage()

        create_group = Adw.PreferencesGroup(
            title='Create Snapshot',
            description='Capture all current widgets, attached workspace webapps, theme colors, dock, and workspace settings.',
        )
        self.snap_entry = Adw.EntryRow(title='Snapshot Name')
        self.snap_entry.set_text(f"snapshot-{datetime.datetime.now().strftime('%Y%m%d-%H%M')}")
        save_btn = Gtk.Button(label='Save', valign=Gtk.Align.CENTER)
        save_btn.add_css_class('suggested-action')
        save_btn.connect('clicked', self._on_save_snapshot)
        self.snap_entry.add_suffix(save_btn)
        create_group.add(self.snap_entry)
        page.add(create_group)

        self.snap_group = Adw.PreferencesGroup(
            title='Saved Snapshots',
            description=f'Backups are stored in {BACKUP_DIR}',
        )
        page.add(self.snap_group)
        self.snap_rows = []
        self._refresh_snapshots()
        return page

    def _on_save_snapshot(self, *_):
        try:
            name = save_snapshot(self.settings, self.snap_entry.get_text())
            self.snap_entry.set_text(f"snapshot-{datetime.datetime.now().strftime('%Y%m%d-%H%M')}")
            self._refresh_snapshots()
            self.toast(f'Saved snapshot "{name}"')
        except Exception as exc:
            self.toast(f'Save failed: {exc}')

    def _refresh_snapshots(self):
        for r in self.snap_rows:
            self.snap_group.remove(r)
        self.snap_rows.clear()

        snaps = list_snapshots()
        if not snaps:
            empty = Adw.ActionRow(title='No snapshots saved yet', subtitle='Use Create Snapshot above to save your current desktop.')
            self.snap_group.add(empty)
            self.snap_rows.append(empty)
            return

        for snap in snaps:
            row = Adw.ActionRow(
                title=escape_markup(snap['name']),
                subtitle=escape_markup(snap['savedAt'] or snap['file']),
            )
            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)

            load_b = Gtk.Button(label='Load')
            load_b.connect('clicked', lambda _b, s=snap: self._on_load_snap(s))

            backup_b = Gtk.Button(label='Backup')
            backup_b.connect('clicked', lambda _b, s=snap: self._on_backup_snap(s))

            del_b = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text='Delete snapshot')
            del_b.add_css_class('destructive-action')
            del_b.connect('clicked', lambda _b, s=snap: self._on_delete_snap(s))

            btns.append(load_b)
            btns.append(backup_b)
            btns.append(del_b)
            row.add_suffix(btns)
            self.snap_group.add(row)
            self.snap_rows.append(row)

    def _on_load_snap(self, snap):
        try:
            load_snapshot(self.settings, snap['file'])
            self._sync_color_buttons()
            self.toast(f'Loaded snapshot "{snap["name"]}"')
        except Exception as exc:
            self.toast(f'Load failed: {exc}')

    def _on_backup_snap(self, snap):
        try:
            safe_file = os.path.basename(snap['file'])
            src = os.path.join(SNAP_DIR, safe_file)
            base = safe_file[:-5] if safe_file.endswith('.json') else safe_file
            stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            dst = os.path.join(BACKUP_DIR, f'{base}-{stamp}.json')
            shutil.copy2(src, dst)
            self.toast(f'Backed up to {os.path.basename(dst)}')
        except OSError as exc:
            self.toast(f'Backup failed: {exc}')

    def _on_delete_snap(self, snap):
        try:
            safe_file = os.path.basename(snap['file'])
            path = os.path.join(SNAP_DIR, safe_file)
            if os.path.exists(path):
                os.remove(path)
            self._refresh_snapshots()
            self.toast(f'Deleted snapshot "{snap["name"]}"')
        except OSError as exc:
            self.toast(f'Delete failed: {exc}')

    # ---- Theme page ----

    def _build_theme_page(self):
        page = Adw.PreferencesPage()

        colors_group = Adw.PreferencesGroup(
            title='Desktop Colors',
            description='Changes apply live to the J_OS desktop surface, vitals bar, and attached webapps.',
        )
        for key, title, sub in [
            ('theme-vitals-bg', 'Vitals Bar Color', 'Bottom vitals rail and corner Gear button background'),
            ('theme-widget-bg', 'Widgets Color', 'Background fill of NOW PLAYING, NODE, CLIPBOARD, and SCRATCH cards'),
            ('theme-webapp-color', 'Attached Webapps Color', 'Frame border and glow around Workspace 1 and 2 webapps'),
            ('theme-text-color', 'J_OS Text Color', 'Primary text inside widgets and vitals'),
            ('theme-accent-color', 'J_OS Accent Color', 'Card titles, active buttons, sliders, and sparklines'),
        ]:
            row = Adw.ActionRow(title=title, subtitle=sub)
            rgba = Gdk.RGBA()
            if not rgba.parse(self.settings.get_string(key)):
                rgba.parse('#55e6ff')
            dialog = Gtk.ColorDialog(with_alpha=True)
            btn = Gtk.ColorDialogButton(dialog=dialog, rgba=rgba, valign=Gtk.Align.CENTER)
            btn.connect('notify::rgba', self._on_color_changed, key)
            self.color_buttons[key] = btn
            row.add_suffix(btn)
            row.set_activatable_widget(btn)
            colors_group.add(row)
        page.add(colors_group)

        presets_group = Adw.PreferencesGroup(title='Theme Presets')
        for label, values in PRESETS:
            row = Adw.ActionRow(title=label)
            apply_b = Gtk.Button(label='Apply', valign=Gtk.Align.CENTER)
            apply_b.connect('clicked', lambda _b, v=values, n=label: self._apply_preset(n, v))
            row.add_suffix(apply_b)
            presets_group.add(row)
        page.add(presets_group)

        reset_group = Adw.PreferencesGroup()
        reset_row = Adw.ActionRow(title='Reset Theme Colors', subtitle='Restore default J_OS Cyan palette')
        reset_b = Gtk.Button(label='Reset', valign=Gtk.Align.CENTER)
        reset_b.add_css_class('destructive-action')
        reset_b.connect('clicked', self._on_reset_theme)
        reset_row.add_suffix(reset_b)
        reset_group.add(reset_row)
        page.add(reset_group)

        return page

    def _on_color_changed(self, btn, _pspec, key):
        if self._syncing_colors:
            return
        self.settings.set_string(key, rgba_to_css(btn.get_rgba()))

    def _sync_color_buttons(self):
        self._syncing_colors = True
        try:
            for key, btn in self.color_buttons.items():
                rgba = Gdk.RGBA()
                if rgba.parse(self.settings.get_string(key)):
                    btn.set_rgba(rgba)
        finally:
            self._syncing_colors = False

    def _apply_preset(self, name, values):
        for k, v in values.items():
            self.settings.set_string(k, v)
        self._sync_color_buttons()
        self.toast(f'Applied theme "{name}"')

    def _on_reset_theme(self, *_):
        for k in self.color_buttons:
            self.settings.reset(k)
        self._sync_color_buttons()
        self.toast('Theme reset to defaults')


if __name__ == '__main__':
    tab = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ('snapshots', 'theme') else 'snapshots'
    sys.exit(ManagerApp(tab).run(sys.argv))
