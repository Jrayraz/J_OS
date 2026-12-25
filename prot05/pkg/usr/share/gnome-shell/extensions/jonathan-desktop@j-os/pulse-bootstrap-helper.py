#!/usr/bin/python3
"""J_OS PULSE News Desktop Bootstrap GUI.

Guides the user through configuring the PULSE News Desktop:
  - ZIP / postal code entry with automatic lookup (e.g. 65793 -> Willow Springs,
    Missouri, United States) plus editable City / State / Country confirmation
    for offline or custom locations:
      * Workspace 1: Country headlines
      * Workspace 2: State news
      * Workspace 3: Local news
  - Five input areas for custom news topics displayed in five tabs (1 per topic)
    in the Workspace 4 PULSE news webapp.

Usage:
  pulse-bootstrap-helper.py [--force] [--no-switch]
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'
APP_ID = 'org.jos.PulseBootstrap'

DATA_DIR = os.path.join(
    os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')),
    'j-os',
)
PULSE_CONFIG_PATH = os.path.join(DATA_DIR, 'pulse-config.json')
APPS_DIR = os.path.expanduser('~/.local/share/applications')

USER_AGENT = 'J_OS-Pulse-Desktop/2.0.7 (+https://local.invalid/j-os)'

# Offline fallback: US 3-digit ZIP prefix ranges -> (State Name, State Abbr)
US_ZIP3_RANGES = [
    (5, 5, 'New York', 'NY'),
    (6, 9, 'Puerto Rico', 'PR'),
    (10, 27, 'Massachusetts', 'MA'),
    (28, 29, 'Rhode Island', 'RI'),
    (30, 38, 'New Hampshire', 'NH'),
    (39, 49, 'Maine', 'ME'),
    (50, 59, 'Vermont', 'VT'),
    (60, 69, 'Connecticut', 'CT'),
    (70, 89, 'New Jersey', 'NJ'),
    (100, 149, 'New York', 'NY'),
    (150, 196, 'Pennsylvania', 'PA'),
    (197, 199, 'Delaware', 'DE'),
    (200, 205, 'District of Columbia', 'DC'),
    (206, 219, 'Maryland', 'MD'),
    (220, 246, 'Virginia', 'VA'),
    (247, 268, 'West Virginia', 'WV'),
    (270, 289, 'North Carolina', 'NC'),
    (290, 299, 'South Carolina', 'SC'),
    (300, 319, 'Georgia', 'GA'),
    (320, 349, 'Florida', 'FL'),
    (350, 369, 'Alabama', 'AL'),
    (370, 385, 'Tennessee', 'TN'),
    (386, 397, 'Mississippi', 'MS'),
    (398, 399, 'Georgia', 'GA'),
    (400, 427, 'Kentucky', 'KY'),
    (430, 459, 'Ohio', 'OH'),
    (460, 479, 'Indiana', 'IN'),
    (480, 499, 'Michigan', 'MI'),
    (500, 528, 'Iowa', 'IA'),
    (530, 549, 'Wisconsin', 'WI'),
    (550, 567, 'Minnesota', 'MN'),
    (570, 577, 'South Dakota', 'SD'),
    (580, 588, 'North Dakota', 'ND'),
    (590, 599, 'Montana', 'MT'),
    (600, 629, 'Illinois', 'IL'),
    (630, 658, 'Missouri', 'MO'),
    (660, 679, 'Kansas', 'KS'),
    (680, 693, 'Nebraska', 'NE'),
    (700, 714, 'Louisiana', 'LA'),
    (716, 729, 'Arkansas', 'AR'),
    (730, 749, 'Oklahoma', 'OK'),
    (750, 799, 'Texas', 'TX'),
    (800, 816, 'Colorado', 'CO'),
    (820, 831, 'Wyoming', 'WY'),
    (832, 838, 'Idaho', 'ID'),
    (840, 847, 'Utah', 'UT'),
    (850, 865, 'Arizona', 'AZ'),
    (870, 884, 'New Mexico', 'NM'),
    (885, 885, 'Texas', 'TX'),
    (889, 898, 'Nevada', 'NV'),
    (900, 961, 'California', 'CA'),
    (967, 968, 'Hawaii', 'HI'),
    (970, 979, 'Oregon', 'OR'),
    (980, 994, 'Washington', 'WA'),
    (995, 999, 'Alaska', 'AK'),
]

PULSE_WORKSPACES = [
    (1, 'country', 'PULSE — Country Headlines'),
    (2, 'state', 'PULSE — State News'),
    (3, 'local', 'PULSE — Local News'),
    (4, 'topics', 'PULSE — Topic Tabs'),
]


# ---------------------------------------------------------------------------
# Pure helper functions (importable & unit-testable without a display)
# ---------------------------------------------------------------------------

def escape_markup(text):
    """Escape &, <, > for GTK / Adwaita Pango markup fields."""
    s = str(text or '')
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def offline_us_zip_state(zip_code):
    """Return (state_name, state_abbr) from a 5-digit US ZIP prefix, or (None, None)."""
    clean = re.sub(r'[^0-9]', '', str(zip_code or ''))
    if len(clean) < 5:
        return None, None
    prefix = int(clean[:3])
    for lo, hi, state, abbr in US_ZIP3_RANGES:
        if lo <= prefix <= hi:
            return state, abbr
    return None, None


def _http_get_json(url, timeout=5):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(131072).decode('utf-8', errors='replace'))


def lookup_zip_code(raw_zip):
    """Resolve a ZIP / postal code to city, state, country, country_code.

    Uses Zippopotam.us (US 5-digit) -> Nominatim OSM fallback -> offline US ZIP3 prefix.
    Never raises; always returns a dict with `ok`, `source`, `zip`, `city`, `state`,
    `country`, `country_code`, and `note`.
    """
    z = str(raw_zip or '').strip()
    result = {
        'ok': False,
        'source': 'none',
        'zip': z,
        'city': '',
        'state': '',
        'country': 'United States',
        'country_code': 'US',
        'note': '',
    }
    if not z:
        result['note'] = 'Enter a ZIP or postal code.'
        return result

    us_match = re.fullmatch(r'(\d{5})(?:-\d{4})?', z)
    if us_match:
        zip5 = us_match.group(1)
        result['zip'] = zip5
        # 1. Zippopotam.us (free, no key, instant JSON)
        try:
            data = _http_get_json(f'https://api.zippopotam.us/us/{zip5}', timeout=5)
            places = data.get('places') or []
            if places:
                p0 = places[0]
                result['ok'] = True
                result['source'] = 'zippopotam'
                result['city'] = str(p0.get('place name') or '').strip()
                result['state'] = str(p0.get('state') or '').strip()
                result['country'] = str(data.get('country') or 'United States').strip()
                result['country_code'] = str(data.get('country abbreviation') or 'US').upper()
                result['note'] = f"Resolved {zip5} -> {result['city']}, {result['state']}, {result['country']}"
                return result
        except Exception:
            pass

    # 2. OpenStreetMap Nominatim fallback (works for US & international postal codes)
    try:
        qs = urllib.parse.urlencode({
            'postalcode': z,
            'format': 'json',
            'addressdetails': 1,
            'limit': 1,
        })
        items = _http_get_json(f'https://nominatim.openstreetmap.org/search?{qs}', timeout=6)
        if isinstance(items, list) and items:
            addr = items[0].get('address') or {}
            city = (
                addr.get('city')
                or addr.get('town')
                or addr.get('village')
                or addr.get('hamlet')
                or addr.get('municipality')
                or addr.get('county')
                or ''
            )
            state = addr.get('state') or addr.get('region') or addr.get('province') or ''
            country = addr.get('country') or 'United States'
            cc = str(addr.get('country_code') or 'US').upper()
            result['ok'] = bool(city or state)
            result['source'] = 'nominatim'
            result['city'] = str(city).strip()
            result['state'] = str(state).strip()
            result['country'] = str(country).strip()
            result['country_code'] = cc
            result['note'] = f"Resolved {z} -> {', '.join(x for x in (result['city'], result['state'], result['country']) if x)}"
            return result
    except Exception:
        pass

    # 3. Offline US ZIP3 prefix fallback
    if us_match:
        state, _abbr = offline_us_zip_state(us_match.group(1))
        if state:
            result['ok'] = True
            result['source'] = 'offline-zip3'
            result['state'] = state
            result['country'] = 'United States'
            result['country_code'] = 'US'
            result['note'] = f'Offline mode: resolved state {state}, United States — enter your city below.'
            return result

    result['note'] = 'Could not resolve automatically (offline or unknown code) — enter City, State, and Country below.'
    return result


def load_ext_settings():
    from gi.repository import Gio
    src = Gio.SettingsSchemaSource.new_from_directory(
        SCHEMA_DIR, Gio.SettingsSchemaSource.get_default(), False)
    schema = src.lookup(SCHEMA_ID, True)
    if not schema:
        schema = Gio.SettingsSchemaSource.get_default().lookup(SCHEMA_ID, True)
    if not schema:
        raise RuntimeError(f'Missing compiled schema {SCHEMA_ID} in {SCHEMA_DIR}')
    return Gio.Settings.new_full(schema, None, None)


def parse_topics_json(raw):
    try:
        items = json.loads(raw or '[]')
        if isinstance(items, list):
            return [str(x).strip() for x in items][:5]
    except Exception:
        pass
    return []


def read_pulse_config(settings=None):
    """Load current PULSE settings from GSettings and/or pulse-config.json."""
    cfg = {
        'configured': False,
        'zip': '',
        'city': '',
        'state': '',
        'country': 'United States',
        'country_code': 'US',
        'topics': ['', '', '', '', ''],
    }
    if os.path.isfile(PULSE_CONFIG_PATH):
        try:
            with open(PULSE_CONFIG_PATH, 'r', encoding='utf-8') as fh:
                doc = json.load(fh)
            for k in ('configured', 'zip', 'city', 'state', 'country', 'country_code'):
                if k in doc:
                    cfg[k] = doc[k]
            if isinstance(doc.get('topics'), list):
                topics = [str(t).strip() for t in doc['topics']][:5]
                while len(topics) < 5:
                    topics.append('')
                cfg['topics'] = topics
        except Exception:
            pass

    if settings is not None:
        try:
            cfg['configured'] = bool(settings.get_boolean('pulse-configured'))
            cfg['zip'] = settings.get_string('pulse-zip').strip() or cfg['zip']
            cfg['city'] = settings.get_string('pulse-city').strip() or cfg['city']
            cfg['state'] = settings.get_string('pulse-state').strip() or cfg['state']
            cfg['country'] = settings.get_string('pulse-country').strip() or cfg['country']
            cfg['country_code'] = settings.get_string('pulse-country-code').strip() or cfg['country_code']
            gs_topics = parse_topics_json(settings.get_string('pulse-topics'))
            if gs_topics:
                while len(gs_topics) < 5:
                    gs_topics.append('')
                cfg['topics'] = gs_topics
        except Exception:
            pass
    return cfg


def create_pulse_desktop_files(apps_dir=APPS_DIR):
    """Create ~/.local/share/applications/jos-pulse-ws{1..4}.desktop launchers."""
    os.makedirs(apps_dir, exist_ok=True)
    created = []
    for ws_num, route, title in PULSE_WORKSPACES:
        stem = f'jos-pulse-ws{ws_num}'
        path = os.path.join(apps_dir, f'{stem}.desktop')
        content = (
            '[Desktop Entry]\n'
            'Version=1.0\n'
            'Type=Application\n'
            'Terminal=false\n'
            f'Name={title}\n'
            f'Comment=J_OS PULSE Desktop Workspace {ws_num} news surface ({route})\n'
            f'Exec=/usr/bin/j-os-pulse-webapp {ws_num}\n'
            'Icon=internet-news-reader\n'
            f'StartupWMClass={stem}\n'
            'Categories=Network;News;\n'
            'NoDisplay=true\n'
        )
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(content)
        os.chmod(path, 0o644)
        created.append(f'{stem}.desktop')

    try:
        if shutil.which('update-desktop-database'):
            subprocess.run(
                ['update-desktop-database', apps_dir],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
    except Exception:
        pass
    return created


def remove_from_dock_favorites(desktop_ids):
    try:
        from gi.repository import Gio
        shell_settings = Gio.Settings.new('org.gnome.shell')
        favs = list(shell_settings.get_strv('favorite-apps'))
        hide = {d.lower() for d in desktop_ids if d}
        filtered = [a for a in favs if a.lower() not in hide]
        if filtered != favs:
            shell_settings.set_strv('favorite-apps', filtered)
    except Exception:
        pass


def save_pulse_config(settings, *, zip_code, city, state, country, country_code, topics, switch_to_pulse=True):
    """Persist PULSE configuration to pulse-config.json, .desktop files, and GSettings."""
    clean_topics = [str(t or '').strip() for t in topics[:5]]
    while len(clean_topics) < 5:
        clean_topics.append('')

    theme = {}
    if settings is not None:
        for k in ('theme-vitals-bg', 'theme-widget-bg', 'theme-webapp-color', 'theme-text-color', 'theme-accent-color'):
            try:
                theme[k] = settings.get_string(k)
            except Exception:
                pass

    os.makedirs(DATA_DIR, exist_ok=True)
    preserved_local_feeds = None
    if os.path.isfile(PULSE_CONFIG_PATH):
        try:
            with open(PULSE_CONFIG_PATH, 'r', encoding='utf-8') as fh:
                prev = json.load(fh)
            if isinstance(prev.get('local_feeds'), list):
                preserved_local_feeds = prev['local_feeds']
        except Exception:
            pass

    payload = {
        'formatVersion': 1,
        'configured': True,
        'updatedAt': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'zip': str(zip_code or '').strip(),
        'city': str(city or '').strip(),
        'state': str(state or '').strip(),
        'country': str(country or 'United States').strip() or 'United States',
        'country_code': (str(country_code or 'US').strip() or 'US').upper(),
        'topics': clean_topics,
        'theme': theme,
    }
    if preserved_local_feeds is not None:
        payload['local_feeds'] = preserved_local_feeds
    tmp = PULSE_CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, indent=2)
        fh.write('\n')
    os.replace(tmp, PULSE_CONFIG_PATH)

    desktop_ids = create_pulse_desktop_files()
    remove_from_dock_favorites(desktop_ids)

    if settings is not None:
        settings.delay()
        try:
            settings.set_string('pulse-zip', payload['zip'])
            settings.set_string('pulse-city', payload['city'])
            settings.set_string('pulse-state', payload['state'])
            settings.set_string('pulse-country', payload['country'])
            settings.set_string('pulse-country-code', payload['country_code'])
            settings.set_string('pulse-topics', json.dumps(clean_topics))
            settings.set_boolean('pulse-configured', True)
            if switch_to_pulse:
                settings.set_string('active-desktop', 'pulse')
        finally:
            settings.apply()

    return payload


def ensure_pulse_server_started():
    """Start local PULSE news server in the background if not already listening."""
    try:
        with urllib.request.urlopen('http://127.0.0.1:17420/api/health', timeout=0.6) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass

    server_bin = shutil.which('j-os-pulse-server')
    cmd = [server_bin] if server_bin else ['/usr/bin/python3', os.path.join(EXT_DIR, 'pulse-news-server.py')]
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# GTK4 / Libadwaita GUI Application
# ---------------------------------------------------------------------------

def run_gui(switch_to_pulse=True):
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Gdk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    CSS = b"""
    window.jos-pulse-setup {
        background-color: #07131d;
    }
    .jos-hero-card {
        background-color: rgba(10, 28, 42, 0.92);
        border: 1px solid rgba(85, 230, 255, 0.28);
        border-radius: 14px;
        padding: 16px 18px;
    }
    .jos-badge {
        color: #55e6ff;
        font-weight: 700;
        font-size: 11px;
        letter-spacing: 1.5px;
    }
    .jos-heading {
        font-size: 20px;
        font-weight: 700;
        color: #e7fbff;
    }
    .jos-body {
        color: #b8dce6;
        font-size: 13px;
    }
    .jos-status-ok {
        color: #5ef2a8;
        font-weight: 600;
        font-size: 12.5px;
    }
    .jos-status-warn {
        color: #ffd166;
        font-weight: 600;
        font-size: 12.5px;
    }
    .jos-step-pill {
        background-color: rgba(85, 230, 255, 0.14);
        border: 1px solid rgba(85, 230, 255, 0.35);
        border-radius: 999px;
        padding: 3px 10px;
        color: #55e6ff;
        font-size: 11px;
        font-weight: 700;
    }
    """

    class PulseBootstrapApp(Adw.Application):
        def __init__(self, settings, switch_after):
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
            self.settings = settings
            self.switch_after = switch_after
            self.win = None
            self.toast_overlay = None
            self._lookup_seq = 0
            self._country_code = 'US'

        def do_activate(self):
            if self.win:
                self.win.present()
                return

            Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

            cfg = read_pulse_config(self.settings)
            self._country_code = cfg.get('country_code') or 'US'

            self.win = Adw.ApplicationWindow(
                application=self,
                title='J_OS PULSE Desktop Setup',
                default_width=660,
                default_height=740,
            )
            self.win.add_css_class('jos-pulse-setup')

            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_title_widget(Adw.WindowTitle(
                title='PULSE Desktop Bootstrap',
                subtitle='News Location & 5-Topic Tab Setup',
            ))
            pill = Gtk.Label(label='PULSE DESKTOP')
            pill.add_css_class('jos-step-pill')
            header.pack_end(pill)
            toolbar.add_top_bar(header)

            scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            clamp = Adw.Clamp(
                maximum_size=580,
                margin_top=18,
                margin_bottom=20,
                margin_start=20,
                margin_end=20,
            )
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            # Hero overview
            hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            hero.add_css_class('jos-hero-card')
            badge = Gtk.Label(label='DESKTOP 2  •  LIVE NEWS COMMAND CENTER', xalign=0)
            badge.add_css_class('jos-badge')
            hero.append(badge)
            heading = Gtk.Label(label='Configure Your PULSE News Desktop', xalign=0, wrap=True)
            heading.add_css_class('jos-heading')
            hero.append(heading)
            body = Gtk.Label(
                label=(
                    'Enter your ZIP code so PULSE automatically maps your location across '
                    'Workspaces 1–3 (Country headlines, State news, and Local news), then '
                    'choose five topics to display as five tabs on Workspace 4.'
                ),
                xalign=0,
                wrap=True,
            )
            body.add_css_class('jos-body')
            hero.append(body)
            root.append(hero)

            # Section 1: ZIP Code & Location
            loc_group = Adw.PreferencesGroup(
                title='1. Location (Workspaces 1, 2 &amp; 3)',
                description='Example: 65793 resolves to Willow Springs, Missouri, United States.',
            )

            self.zip_row = Adw.EntryRow(title='ZIP / Postal Code')
            self.zip_row.set_text(cfg.get('zip', ''))
            self.zip_row.connect('entry-activated', lambda _r: self._trigger_zip_lookup())

            self.lookup_spinner = Gtk.Spinner()
            self.lookup_spinner.set_visible(False)
            self.lookup_btn = Gtk.Button(label='Lookup ZIP', valign=Gtk.Align.CENTER)
            self.lookup_btn.add_css_class('suggested-action')
            self.lookup_btn.connect('clicked', lambda _b: self._trigger_zip_lookup())
            self.zip_row.add_suffix(self.lookup_spinner)
            self.zip_row.add_suffix(self.lookup_btn)
            loc_group.add(self.zip_row)

            self.city_row = Adw.EntryRow(title='Workspace 3 — Local City / Town')
            self.city_row.set_text(cfg.get('city', ''))
            loc_group.add(self.city_row)

            self.state_row = Adw.EntryRow(title='Workspace 2 — State / Region')
            self.state_row.set_text(cfg.get('state', ''))
            loc_group.add(self.state_row)

            self.country_row = Adw.EntryRow(title='Workspace 1 — Country Headlines')
            self.country_row.set_text(cfg.get('country', 'United States') or 'United States')
            loc_group.add(self.country_row)

            root.append(loc_group)

            self.lookup_status = Gtk.Label(label='', xalign=0, wrap=True)
            self.lookup_status.set_visible(False)
            root.append(self.lookup_status)

            # Live Workspace 1-3 Preview
            self.preview_group = Adw.PreferencesGroup(title='Workspace Feed Mapping')
            self.ws1_preview = Adw.ActionRow(title='Workspace 1 — Country Headlines')
            self.ws2_preview = Adw.ActionRow(title='Workspace 2 — State News')
            self.ws3_preview = Adw.ActionRow(title='Workspace 3 — Local News')
            self.preview_group.add(self.ws1_preview)
            self.preview_group.add(self.ws2_preview)
            self.preview_group.add(self.ws3_preview)
            root.append(self.preview_group)

            for r in (self.city_row, self.state_row, self.country_row):
                r.connect('changed', lambda _w: self._refresh_previews())

            # Section 2: Workspace 4 — 5 Topics
            topics_group = Adw.PreferencesGroup(
                title='2. Workspace 4 — Five Custom Topic Tabs',
                description='Each topic becomes its own dedicated live news tab in the Workspace 4 PULSE webapp.',
            )
            self.topic_rows = []
            saved_topics = cfg.get('topics') or ['', '', '', '', '']
            hints = [
                'Topic 1 (e.g. Technology)',
                'Topic 2 (e.g. Science)',
                'Topic 3 (e.g. Finance)',
                'Topic 4 (e.g. Linux)',
                'Topic 5 (e.g. Sports)',
            ]
            for idx in range(5):
                row = Adw.EntryRow(title=hints[idx])
                row.set_text(saved_topics[idx] if idx < len(saved_topics) else '')
                topics_group.add(row)
                self.topic_rows.append(row)
            root.append(topics_group)

            self.error_label = Gtk.Label(label='', xalign=0, wrap=True)
            self.error_label.add_css_class('jos-status-warn')
            self.error_label.set_visible(False)
            root.append(self.error_label)

            # Bottom actions
            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(6)
            cancel_btn = Gtk.Button(label='Cancel')
            cancel_btn.connect('clicked', lambda _b: self.quit())
            nav.append(cancel_btn)

            nav.append(Gtk.Box(hexpand=True))

            self.save_btn = Gtk.Button(label='Save & Launch PULSE Desktop')
            self.save_btn.add_css_class('suggested-action')
            self.save_btn.connect('clicked', lambda _b: self._on_save())
            nav.append(self.save_btn)
            root.append(nav)

            clamp.set_child(root)
            scroll.set_child(clamp)

            self.toast_overlay = Adw.ToastOverlay()
            self.toast_overlay.set_child(scroll)
            toolbar.set_content(self.toast_overlay)

            # Adw.ApplicationWindow uses set_content(), never set_child()
            self.win.set_content(toolbar)
            self._refresh_previews()
            self.win.present()

        def _toast(self, msg):
            if self.toast_overlay:
                self.toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))

        def _refresh_previews(self):
            country = self.country_row.get_text().strip() or 'United States'
            state = self.state_row.get_text().strip()
            city = self.city_row.get_text().strip()
            self.ws1_preview.set_subtitle(escape_markup(f'{country} national headlines'))
            self.ws2_preview.set_subtitle(
                escape_markup(f'{state} state news') if state else 'Enter ZIP or State above'
            )
            local_txt = ', '.join(x for x in (city, state) if x)
            self.ws3_preview.set_subtitle(
                escape_markup(f'{local_txt} local news') if local_txt else 'Enter ZIP or City above'
            )

        def _trigger_zip_lookup(self):
            raw_zip = self.zip_row.get_text().strip()
            if not raw_zip:
                self._set_lookup_status('Please enter a ZIP or postal code first.', ok=False)
                return
            self._lookup_seq += 1
            seq = self._lookup_seq
            self.lookup_btn.set_sensitive(False)
            self.lookup_spinner.set_visible(True)
            self.lookup_spinner.start()
            self._set_lookup_status(f'Looking up {raw_zip}…', ok=True)

            def worker():
                info = lookup_zip_code(raw_zip)
                GLib.idle_add(self._on_lookup_done, seq, info)

            threading.Thread(target=worker, daemon=True).start()

        def _on_lookup_done(self, seq, info):
            if seq != self._lookup_seq:
                return False
            self.lookup_spinner.stop()
            self.lookup_spinner.set_visible(False)
            self.lookup_btn.set_sensitive(True)

            if info.get('zip'):
                self.zip_row.set_text(info['zip'])
            if info.get('city'):
                self.city_row.set_text(info['city'])
            if info.get('state'):
                self.state_row.set_text(info['state'])
            if info.get('country'):
                self.country_row.set_text(info['country'])
            if info.get('country_code'):
                self._country_code = info['country_code']

            self._set_lookup_status(info.get('note', ''), ok=bool(info.get('ok')))
            self._refresh_previews()
            return False

        def _set_lookup_status(self, text, ok=True):
            self.lookup_status.remove_css_class('jos-status-ok')
            self.lookup_status.remove_css_class('jos-status-warn')
            self.lookup_status.add_css_class('jos-status-ok' if ok else 'jos-status-warn')
            self.lookup_status.set_text(text)
            self.lookup_status.set_visible(bool(text))

        def _on_save(self):
            self.error_label.set_visible(False)
            zip_code = self.zip_row.get_text().strip()
            city = self.city_row.get_text().strip()
            state = self.state_row.get_text().strip()
            country = self.country_row.get_text().strip() or 'United States'
            topics = [row.get_text().strip() for row in self.topic_rows]

            if not zip_code and not (city or state):
                self.error_label.set_text('Please enter your ZIP code (or fill in City and State) for Workspaces 1–3.')
                self.error_label.set_visible(True)
                return

            if not any(topics):
                self.error_label.set_text('Please enter at least one topic (up to five) for Workspace 4 tabs.')
                self.error_label.set_visible(True)
                return

            # If user entered a ZIP without clicking Lookup and left state blank, resolve on a worker thread
            if zip_code and not state:
                self.save_btn.set_sensitive(False)
                self.lookup_btn.set_sensitive(False)
                self.lookup_spinner.set_visible(True)
                self.lookup_spinner.start()
                self._set_lookup_status(f'Resolving {zip_code} before saving…', ok=True)

                def worker():
                    quick = lookup_zip_code(zip_code)
                    GLib.idle_add(
                        self._finish_save,
                        zip_code,
                        city or quick.get('city', ''),
                        state or quick.get('state', ''),
                        quick.get('country') or country,
                        quick.get('country_code') or self._country_code,
                        topics,
                    )

                threading.Thread(target=worker, daemon=True).start()
                return

            self._finish_save(zip_code, city, state, country, self._country_code, topics)

        def _finish_save(self, zip_code, city, state, country, country_code, topics):
            self.lookup_spinner.stop()
            self.lookup_spinner.set_visible(False)
            self.save_btn.set_sensitive(True)
            self.lookup_btn.set_sensitive(True)
            try:
                save_pulse_config(
                    self.settings,
                    zip_code=zip_code,
                    city=city,
                    state=state,
                    country=country,
                    country_code=country_code,
                    topics=topics,
                    switch_to_pulse=self.switch_after,
                )
                ensure_pulse_server_started()
                self.quit()
            except Exception as exc:
                self.error_label.set_text(f'Could not save PULSE configuration: {exc}')
                self.error_label.set_visible(True)
            return False

    settings = load_ext_settings()
    app = PulseBootstrapApp(settings, switch_after=switch_to_pulse)
    return app.run(None)


def main(argv=None):
    parser = argparse.ArgumentParser(description='J_OS PULSE News Desktop Bootstrap GUI')
    parser.add_argument('--force', action='store_true', help='Always open the PULSE setup GUI')
    parser.add_argument('--no-switch', action='store_true', help='Save config without switching active desktop to PULSE')
    args = parser.parse_args(argv)
    return run_gui(switch_to_pulse=not args.no_switch)


if __name__ == '__main__':
    sys.exit(main())
