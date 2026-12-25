#!/usr/bin/python3
"""J_OS Clock, Timer, Countdown, Calendar, World Clock & Google Calendar Sync GUI.

Usage:
  clock-calendar-helper.py [--tab clock|timer|countdown|calendar|world|gcal]
"""

import calendar
import datetime
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from zoneinfo import ZoneInfo, available_timezones

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

from jos_theme import escape_markup, install_live_theme, load_jos_settings
from jos_alarm_audio import SOUND_CATALOG, play_once_blocking
from gcal_sync import (
    CalendarStore,
    DATA_DIR,
    GoogleCalendarClient,
    find_downloaded_oauth_json,
    open_in_chrome,
    parse_google_client_json,
)

APP_ID = 'org.jos.ClockCalendar'
STATE_PATH = os.path.join(DATA_DIR, 'clock-state.json')
WORLD_PATH = os.path.join(DATA_DIR, 'world-clocks.json')
ALARMS_PATH = os.path.join(DATA_DIR, 'alarms.json')
DAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
SOUND_LABEL_MAP = dict(SOUND_CATALOG)


def spawn_alarm_alert(args: list[str]):
    """Spawn the standalone alarm/countdown audio & popup runner cleanly."""
    helper_bin = '/usr/bin/j-os-alarm-alert'
    local_script = os.path.join(EXT_DIR, 'alarm-alert-helper.py')
    if os.path.isfile(local_script):
        cmd = ['/usr/bin/python3', local_script, *args]
    elif os.path.isfile(helper_bin) and os.access(helper_bin, os.X_OK):
        cmd = [helper_bin, *args]
    else:
        return
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def format_alarm_days(days: list[int]) -> str:
    clean = sorted({int(d) for d in (days or []) if 0 <= int(d) <= 6})
    if not clean:
        return 'Once'
    if clean == [0, 1, 2, 3, 4, 5, 6]:
        return 'Every Day'
    if clean == [0, 1, 2, 3, 4]:
        return 'Weekdays'
    if clean == [5, 6]:
        return 'Weekends'
    return ', '.join(DAY_LABELS[d] for d in clean)


def next_alarm_delta_str(hour: int, minute: int, days: list[int]) -> str:
    now = datetime.datetime.now()
    clean_days = sorted({int(d) for d in (days or []) if 0 <= int(d) <= 6})
    best = None
    for offset in range(8):
        cand_date = now.date() + datetime.timedelta(days=offset)
        if clean_days and cand_date.weekday() not in clean_days:
            continue
        cand_dt = datetime.datetime(cand_date.year, cand_date.month, cand_date.day, hour, minute)
        if cand_dt > now:
            best = cand_dt
            break
    if best is None:
        return ''
    mins = max(1, int((best - now).total_seconds() // 60))
    d_cnt, rem_m = divmod(mins, 1440)
    h_cnt, m_cnt = divmod(rem_m, 60)
    parts = []
    if d_cnt:
        parts.append(f'{d_cnt}d')
    if h_cnt:
        parts.append(f'{h_cnt}h')
    if m_cnt or not parts:
        parts.append(f'{m_cnt}m')
    return 'in ' + ' '.join(parts)

# Curated city -> IANA timezone aliases layered on top of full zoneinfo.available_timezones()
CITY_ALIASES = [
    ('New York, USA', 'America/New_York'),
    ('Chicago, USA', 'America/Chicago'),
    ('Denver, USA', 'America/Denver'),
    ('Los Angeles, USA', 'America/Los_Angeles'),
    ('Phoenix, USA', 'America/Phoenix'),
    ('Anchorage, USA', 'America/Anchorage'),
    ('Honolulu, USA', 'Pacific/Honolulu'),
    ('Toronto, Canada', 'America/Toronto'),
    ('Vancouver, Canada', 'America/Vancouver'),
    ('Mexico City, Mexico', 'America/Mexico_City'),
    ('Sao Paulo, Brazil', 'America/Sao_Paulo'),
    ('Buenos Aires, Argentina', 'America/Argentina/Buenos_Aires'),
    ('London, UK', 'Europe/London'),
    ('Dublin, Ireland', 'Europe/Dublin'),
    ('Lisbon, Portugal', 'Europe/Lisbon'),
    ('Paris, France', 'Europe/Paris'),
    ('Berlin, Germany', 'Europe/Berlin'),
    ('Madrid, Spain', 'Europe/Madrid'),
    ('Rome, Italy', 'Europe/Rome'),
    ('Amsterdam, Netherlands', 'Europe/Amsterdam'),
    ('Zurich, Switzerland', 'Europe/Zurich'),
    ('Stockholm, Sweden', 'Europe/Stockholm'),
    ('Warsaw, Poland', 'Europe/Warsaw'),
    ('Athens, Greece', 'Europe/Athens'),
    ('Istanbul, Turkey', 'Europe/Istanbul'),
    ('Moscow, Russia', 'Europe/Moscow'),
    ('Cairo, Egypt', 'Africa/Cairo'),
    ('Johannesburg, South Africa', 'Africa/Johannesburg'),
    ('Lagos, Nigeria', 'Africa/Lagos'),
    ('Nairobi, Kenya', 'Africa/Nairobi'),
    ('Dubai, UAE', 'Asia/Dubai'),
    ('Riyadh, Saudi Arabia', 'Asia/Riyadh'),
    ('Mumbai, India', 'Asia/Kolkata'),
    ('New Delhi, India', 'Asia/Kolkata'),
    ('Bangkok, Thailand', 'Asia/Bangkok'),
    ('Singapore', 'Asia/Singapore'),
    ('Hong Kong', 'Asia/Hong_Kong'),
    ('Shanghai, China', 'Asia/Shanghai'),
    ('Beijing, China', 'Asia/Shanghai'),
    ('Taipei, Taiwan', 'Asia/Taipei'),
    ('Seoul, South Korea', 'Asia/Seoul'),
    ('Tokyo, Japan', 'Asia/Tokyo'),
    ('Sydney, Australia', 'Australia/Sydney'),
    ('Melbourne, Australia', 'Australia/Melbourne'),
    ('Brisbane, Australia', 'Australia/Brisbane'),
    ('Perth, Australia', 'Australia/Perth'),
    ('Auckland, New Zealand', 'Pacific/Auckland'),
    ('UTC (Coordinated Universal Time)', 'UTC'),
]

VALID_ZONES = sorted(available_timezones())


def build_zone_catalog():
    entries = []
    seen = set()
    for label, tz in CITY_ALIASES:
        if tz in VALID_ZONES or tz == 'UTC':
            entries.append((label, tz))
            seen.add((label.lower(), tz))
    for tz in VALID_ZONES:
        if tz.startswith(('Etc/', 'SystemV/', 'posix/', 'right/')):
            continue
        pretty = tz.replace('_', ' ').replace('/', ' — ')
        if (pretty.lower(), tz) not in seen:
            entries.append((pretty, tz))
    return entries


ZONE_CATALOG = build_zone_catalog()


def fmt_hms(total_sec, tenths=False):
    s = max(0.0, float(total_sec))
    whole = int(s)
    h = whole // 3600
    m = (whole % 3600) // 60
    sec = whole % 60
    if tenths:
        t = int((s - whole) * 10)
        return f'{h:02d}:{m:02d}:{sec:02d}.{t}'
    return f'{h:02d}:{m:02d}:{sec:02d}'


def parse_duration_input(raw_text):
    """Parse flexible keyboard duration text into total seconds (float) or raise ValueError.

    Supports:
      - HH:MM:SS or HH:MM:SS.t (e.g. '01:25:30', '0:02:15.5')
      - MM:SS (e.g. '12:30', '0:45')
      - Unit expressions (e.g. '1h 15m 20s', '25m', '90s', '2h')
      - Plain number (interpreted as seconds, e.g. '45' -> 45s)
    """
    txt = str(raw_text or '').strip().lower()
    if not txt:
        return 0.0

    # Colon format: HH:MM:SS(.t) or MM:SS(.t)
    if ':' in txt:
        parts = [p.strip() for p in txt.split(':')]
        if len(parts) == 2:
            m_val = int(parts[0])
            s_val = float(parts[1])
            if not math.isfinite(s_val) or m_val < 0 or s_val < 0:
                raise ValueError('Duration cannot be negative or non-finite.')
            return m_val * 60.0 + s_val
        if len(parts) == 3:
            h_val = int(parts[0])
            m_val = int(parts[1])
            s_val = float(parts[2])
            if not math.isfinite(s_val) or h_val < 0 or m_val < 0 or s_val < 0:
                raise ValueError('Duration cannot be negative or non-finite.')
            return h_val * 3600.0 + m_val * 60.0 + s_val
        raise ValueError('Use HH:MM:SS or MM:SS format.')

    # Unit format: e.g. 1h 30m 15s, 12m, 90s
    unit_matches = list(re.finditer(r'(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b', txt))
    if unit_matches:
        remainder = re.sub(r'(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b', '', txt).strip()
        if remainder:
            raise ValueError('Unrecognized duration text.')
        total = 0.0
        for m in unit_matches:
            val = float(m.group(1))
            unit = m.group(2)[0]
            if unit == 'h':
                total += val * 3600.0
            elif unit == 'm':
                total += val * 60.0
            else:
                total += val
        return total

    # Plain numeric value -> seconds
    val = float(txt)
    if not math.isfinite(val) or val < 0:
        raise ValueError('Duration cannot be negative or non-finite.')
    return val


def parse_clock_time_input(raw_text):
    """Parse flexible keyboard time-of-day (e.g. '9:00', '14:30', '2:30 pm', '9am') into 'HH:MM'."""
    txt = str(raw_text or '').strip().lower()
    if not txt:
        raise ValueError('Empty time.')
    m = re.match(r'^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm)?$', txt)
    if not m:
        raise ValueError('Use HH:MM or H:MM AM/PM (e.g. 09:00, 2:30 PM).')
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = m.group(3)
    if minute < 0 or minute > 59:
        raise ValueError('Minutes must be 00–59.')
    if ampm:
        if hour < 1 or hour > 12:
            raise ValueError('12-hour clock hours must be 1–12.')
        if ampm == 'am':
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if hour < 0 or hour > 23:
            raise ValueError('Hours must be 0–23.')
    return f'{hour:02d}:{minute:02d}'


def parse_date_input(raw_text):
    """Parse flexible keyboard date ('YYYY-MM-DD', 'MM/DD/YYYY', 'today', 'tomorrow')."""
    txt = str(raw_text or '').strip().lower()
    if txt == 'today':
        return datetime.date.today()
    if txt == 'tomorrow':
        return datetime.date.today() + datetime.timedelta(days=1)
    if txt == 'yesterday':
        return datetime.date.today() - datetime.timedelta(days=1)
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m-%d-%Y', '%Y/%m/%d'):
        try:
            return datetime.datetime.strptime(txt, fmt).date()
        except ValueError:
            pass
    return datetime.date.fromisoformat(txt)


def send_desktop_notification(title, body):
    try:
        subprocess.Popen(
            ['notify-send', '-a', 'J_OS Clock & Calendar', str(title), str(body)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def load_json_file(path, default):
    try:
        if os.path.isfile(path):
            with open(path, 'r', encoding='utf-8') as fh:
                return json.load(fh)
    except Exception:
        pass
    return default


def save_json_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def parse_event_dt(iso_str):
    try:
        dt = datetime.datetime.fromisoformat(str(iso_str).replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        try:
            return datetime.datetime.fromisoformat(str(iso_str)[:10] + 'T00:00:00')
        except Exception:
            return datetime.datetime.now()


class ClockCalendarApp(Adw.Application):
    def __init__(self, initial_tab='clock'):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.initial_tab = initial_tab
        self.settings = load_jos_settings()
        self.store = CalendarStore()
        self.gcal = GoogleCalendarClient(self.store, self.settings)
        self.win = None
        self.stack = None
        self.toast_overlay = None

        # Timer state
        self.timer_running = False
        self.timer_elapsed = 0.0
        self.timer_started_mono = 0.0
        self.timer_laps = []

        # Countdown state — starts at 00:00:00 (no hardcoded default duration)
        self.cd_running = False
        self.cd_remaining = 0.0
        self.cd_initial = 0.0
        self.cd_started_mono = 0.0
        self.cd_notify = True
        self._syncing_cd_inputs = False
        self._cd_editing = False
        self._timer_editing = False
        self._gcal_watch_source = 0
        self._gcal_watch_since = 0.0

        # Calendar navigation state
        self.cal_selected_date = datetime.date.today()
        self.cal_view_mode = 'month'  # 'month' | 'week' | 'day'
        self.fired_reminders = set()

        # World clocks
        self.world_clocks = load_json_file(WORLD_PATH, [
            {'label': 'New York, USA', 'tz': 'America/New_York'},
            {'label': 'London, UK', 'tz': 'Europe/London'},
            {'label': 'Tokyo, Japan', 'tz': 'Asia/Tokyo'},
        ])

        # Custom Alarms
        self.alarms = self._load_alarms_file()
        self._alarms_mtime = self._get_alarms_mtime()

        self._restore_clock_state()

    def _get_alarms_mtime(self):
        try:
            return os.path.getmtime(ALARMS_PATH)
        except OSError:
            return 0.0

    def _load_alarms_file(self):
        raw = load_json_file(ALARMS_PATH, [])
        if not isinstance(raw, list):
            return []
        cleaned = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                h = max(0, min(23, int(item.get('hour', 7))))
                m = max(0, min(59, int(item.get('minute', 0))))
            except (TypeError, ValueError):
                continue
            days = sorted({int(d) for d in (item.get('days') or []) if str(d).isdigit() and 0 <= int(d) <= 6})
            cleaned.append({
                'id': str(item.get('id') or uuid.uuid4().hex[:8]),
                'hour': h,
                'minute': m,
                'label': str(item.get('label') or 'Alarm').strip() or 'Alarm',
                'enabled': bool(item.get('enabled', True)),
                'days': days,
                'sound': str(item.get('sound') or 'classic'),
                'last_fired_key': str(item.get('last_fired_key') or ''),
            })
        cleaned.sort(key=lambda a: (a['hour'], a['minute'], a['label'].lower()))
        return cleaned

    def _save_alarms_file(self):
        self.alarms.sort(key=lambda a: (a['hour'], a['minute'], a['label'].lower()))
        try:
            save_json_atomic(ALARMS_PATH, self.alarms)
            self._alarms_mtime = self._get_alarms_mtime()
        except OSError:
            pass

    def _restore_clock_state(self):
        st = load_json_file(STATE_PATH, {})
        now_ep = time.time()
        tm = st.get('timer') or {}
        self.timer_elapsed = float(tm.get('elapsed_sec') or 0.0)
        if tm.get('running') and tm.get('started_epoch'):
            self.timer_elapsed += max(0.0, now_ep - float(tm['started_epoch']))
            self.timer_running = True
            self.timer_started_mono = time.monotonic()
        cd = st.get('countdown') or {}
        if cd:
            saved_lbl = str(cd.get('label') or '').strip()
            if saved_lbl:
                self._cd_saved_label = saved_lbl
            self.cd_initial = max(0.0, float(cd.get('initial_sec') or 0.0))
            rem = max(0.0, float(cd.get('remaining_sec') or 0.0))
            expired_while_closed = False
            if cd.get('running') and cd.get('started_epoch'):
                rem = max(0.0, rem - max(0.0, now_ep - float(cd['started_epoch'])))
                self.cd_running = rem > 0
                self.cd_started_mono = time.monotonic()
                if rem <= 0:
                    expired_while_closed = True
            self.cd_remaining = rem if rem > 0 else self.cd_initial
            if expired_while_closed:
                self._persist_clock_state()

    def _persist_clock_state(self):
        now_ep = time.time()
        tm_elapsed = self._current_timer_sec()
        cd_rem = self._current_cd_sec()
        cd_lbl = (
            self.cd_label_row.get_text().strip()
            if getattr(self, 'cd_label_row', None)
            else getattr(self, '_cd_saved_label', 'J_OS Countdown')
        ) or 'J_OS Countdown'
        self._cd_saved_label = cd_lbl
        payload = {
            'timer': {
                'running': self.timer_running,
                'elapsed_sec': tm_elapsed,
                'started_epoch': now_ep if self.timer_running else 0,
            },
            'countdown': {
                'running': self.cd_running,
                'remaining_sec': cd_rem,
                'initial_sec': self.cd_initial,
                'started_epoch': now_ep if self.cd_running else 0,
                'label': cd_lbl,
            },
        }
        try:
            save_json_atomic(STATE_PATH, payload)
        except OSError:
            pass

    def _current_timer_sec(self):
        if self.timer_running:
            return self.timer_elapsed + max(0.0, time.monotonic() - self.timer_started_mono)
        return self.timer_elapsed

    def _current_cd_sec(self):
        if self.cd_running:
            return max(0.0, self.cd_remaining - max(0.0, time.monotonic() - self.cd_started_mono))
        return self.cd_remaining

    def do_command_line(self, command_line):
        args = command_line.get_arguments()
        tab = self.initial_tab
        for i, a in enumerate(args[1:], 1):
            if a == '--tab' and i + 1 < len(args):
                tab = args[i + 1].strip().lower()
            elif a.startswith('--tab='):
                tab = a.split('=', 1)[1].strip().lower()
            elif a in ('alarm', 'clock', 'timer', 'countdown', 'calendar', 'world', 'gcal'):
                tab = a
        if tab in ('alarm', 'clock', 'timer', 'countdown', 'calendar', 'world', 'gcal'):
            self.initial_tab = tab
        self.activate()
        return 0

    def do_activate(self):
        if self.win:
            if self.stack:
                self.stack.set_visible_child_name(self.initial_tab)
            self._sync_alarms_from_disk(force=True)
            self._refresh_calendar_ui()
            self._refresh_gcal_ui()
            self.win.present()
            return

        install_live_theme(self.settings)

        self.win = Adw.ApplicationWindow(
            application=self,
            title='J_OS Clock & Calendar',
            default_width=960,
            default_height=680,
        )
        self.win.add_css_class('jos-app')
        self.win.connect('close-request', self._on_close)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        toolbar.add_top_bar(header)

        self.stack.add_titled_with_icon(self._build_alarm_tab(), 'alarm', 'Alarm', 'alarm-symbolic')
        self.stack.add_titled_with_icon(self._build_clock_tab(), 'clock', 'Clock', 'preferences-system-time-symbolic')
        self.stack.add_titled_with_icon(self._build_timer_tab(), 'timer', 'Timer', 'media-playback-start-symbolic')
        self.stack.add_titled_with_icon(self._build_countdown_tab(), 'countdown', 'Countdown', 'appointment-soon-symbolic')
        self.stack.add_titled_with_icon(self._build_calendar_tab(), 'calendar', 'Calendar', 'x-office-calendar-symbolic')
        self.stack.add_titled_with_icon(self._build_world_tab(), 'world', 'World Clock', 'network-workgroup-symbolic')
        self.stack.add_titled_with_icon(self._build_gcal_tab(), 'gcal', 'Google Sync', 'emblem-synchronizing-symbolic')

        self.stack.set_visible_child_name(self.initial_tab)
        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.win.set_content(self.toast_overlay)

        self._tick_ui()
        GLib.timeout_add(100, self._tick_fast)
        GLib.timeout_add_seconds(1, self._tick_ui)
        GLib.timeout_add_seconds(30, self._check_reminders)
        GLib.timeout_add_seconds(60, self._maybe_auto_sync_gcal)
        self._last_auto_sync_mono = 0.0
        if self.gcal.is_connected():
            GLib.timeout_add(1500, lambda: (self._run_gcal_sync_async(silent=True), False)[1])
        self.win.present()

    def _on_close(self, *_):
        self._stop_gcal_download_watch()
        self._persist_clock_state()
        self.win = None
        return False

    def toast(self, msg):
        if self.toast_overlay:
            self.toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))

    # -----------------------------------------------------------------------
    # Tab 0: Alarm Clock (Custom Alarms + Background Audio Muting + Popup)
    # -----------------------------------------------------------------------
    def _build_alarm_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=20, margin_bottom=20, margin_start=20, margin_end=20)

        top_panel = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        top_panel.add_css_class('jos-panel')
        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True)
        hdr = Gtk.Label(label='J_OS Alarm Clock', xalign=0)
        hdr.add_css_class('jos-title')
        sub = Gtk.Label(
            label='Alarms run even when this window is closed. When an alarm rings, background music/audio is automatically muted until you click Disarm or Shut the fux up.',
            xalign=0, wrap=True,
        )
        sub.add_css_class('jos-muted')
        info_col.append(hdr)
        info_col.append(sub)
        top_panel.append(info_col)

        add_btn = Gtk.Button(label='+ Add Alarm', valign=Gtk.Align.CENTER)
        add_btn.add_css_class('suggested-action')
        add_btn.connect('clicked', lambda _b: self._open_alarm_dialog(None))
        top_panel.append(add_btn)
        box.append(top_panel)

        self.alarm_group = Adw.PreferencesGroup(
            title='Custom Alarms',
            description='Toggle alarms on/off, edit schedules, or click the bell button to test the ringing popup and background audio muting.',
        )
        self.alarm_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.alarm_list.add_css_class('boxed-list')
        self.alarm_group.add(self.alarm_list)
        box.append(self.alarm_group)

        self._rebuild_alarm_rows()
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=740, child=box))

    def _format_alarm_time(self, hour: int, minute: int) -> str:
        use24 = bool(self.settings.get_boolean('clock-use-24h')) if self.settings else False
        if use24:
            return f'{hour:02d}:{minute:02d}'
        ampm = 'AM' if hour < 12 else 'PM'
        h12 = hour % 12 or 12
        return f'{h12}:{minute:02d} {ampm}'

    def _sync_alarms_from_disk(self, force=False):
        mt = self._get_alarms_mtime()
        if force or mt != self._alarms_mtime:
            self._alarms_mtime = mt
            self.alarms = self._load_alarms_file()
            self._rebuild_alarm_rows()

    def _rebuild_alarm_rows(self):
        if not getattr(self, 'alarm_list', None):
            return
        while (c := self.alarm_list.get_first_child()) is not None:
            self.alarm_list.remove(c)
        if not self.alarms:
            self.alarm_list.append(Adw.ActionRow(
                title='No alarms configured yet',
                subtitle='Click "+ Add Alarm" above to set a custom one-time or repeating alarm',
            ))
            return
        for al in self.alarms:
            t_str = self._format_alarm_time(al['hour'], al['minute'])
            days_str = format_alarm_days(al['days'])
            snd_str = SOUND_LABEL_MAP.get(al['sound'], al['sound'])
            eta = next_alarm_delta_str(al['hour'], al['minute'], al['days']) if al['enabled'] else 'Disarmed'
            title = f"{t_str}   —   {al['label']}"
            sub = f"{days_str}  •  {snd_str}  •  {eta}"
            row = Adw.ActionRow(title=escape_markup(title), subtitle=escape_markup(sub))

            sw = Gtk.Switch(active=bool(al['enabled']), valign=Gtk.Align.CENTER, tooltip_text='Arm / Disarm alarm')
            sw.connect('state-set', lambda _s, state, aid=al['id']: self._on_toggle_alarm(aid, state))

            test_b = Gtk.Button(icon_name='alarm-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Test Alarm Popup & Audio Muting')
            test_b.connect('clicked', lambda _b, item=al: self._test_alarm_popup(item))

            edit_b = Gtk.Button(icon_name='document-edit-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Edit Alarm')
            edit_b.connect('clicked', lambda _b, item=al: self._open_alarm_dialog(item))

            del_b = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Delete Alarm')
            del_b.add_css_class('destructive-action')
            del_b.connect('clicked', lambda _b, aid=al['id']: self._delete_alarm(aid))

            for w in (sw, test_b, edit_b, del_b):
                row.add_suffix(w)
            self.alarm_list.append(row)

    def _on_toggle_alarm(self, alarm_id: str, enabled: bool):
        for al in self.alarms:
            if al['id'] == alarm_id:
                al['enabled'] = bool(enabled)
                if enabled:
                    # Allow ringing again if re-armed
                    al['last_fired_key'] = ''
                break
        self._save_alarms_file()
        GLib.idle_add(lambda: (self._rebuild_alarm_rows(), False)[1])
        self.toast('Alarm armed.' if enabled else 'Alarm disarmed.')
        return False

    def _delete_alarm(self, alarm_id: str):
        before = len(self.alarms)
        self.alarms = [a for a in self.alarms if a['id'] != alarm_id]
        if len(self.alarms) != before:
            self._save_alarms_file()
            self._rebuild_alarm_rows()
            self.toast('Deleted alarm.')

    def _test_alarm_popup(self, al: dict):
        spawn_alarm_alert([
            '--mode', 'alarm',
            '--alarm-id', al['id'],
            '--label', al['label'],
            '--time', f"{al['hour']:02d}:{al['minute']:02d}",
            '--sound', al['sound'],
            '--test',
        ])
        self.toast(f"Testing alarm popup for \"{al['label']}\"…")

    def _open_alarm_dialog(self, existing: dict | None):
        dlg = Adw.Window(
            transient_for=self.win, modal=True,
            default_width=480, default_height=560,
            title='Edit Custom Alarm' if existing else 'Add Custom Alarm',
        )
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        now = datetime.datetime.now()
        init_h = int(existing['hour']) if existing else ((now.hour + (1 if now.minute >= 55 else 0)) % 24)
        init_m = int(existing['minute']) if existing else ((now.minute + 5) % 60)

        grp = Adw.PreferencesGroup(title='Alarm Time & Label')
        time_entry = Adw.EntryRow(title='Type Time (e.g. 7:30 AM, 06:15, 22:00)')
        time_entry.set_text(self._format_alarm_time(init_h, init_m))
        grp.add(time_entry)

        h_row = Adw.SpinRow(title='Hour (0–23)', adjustment=Gtk.Adjustment(lower=0, upper=23, step_increment=1, value=init_h))
        m_row = Adw.SpinRow(title='Minute (0–59)', adjustment=Gtk.Adjustment(lower=0, upper=59, step_increment=1, value=init_m))
        syncing = {'flag': False}

        def _from_spins(*_):
            if syncing['flag']:
                return
            syncing['flag'] = True
            try:
                time_entry.set_text(self._format_alarm_time(int(h_row.get_value()), int(m_row.get_value())))
            finally:
                syncing['flag'] = False

        def _from_text(*_):
            if syncing['flag']:
                return
            try:
                parsed = parse_clock_time_input(time_entry.get_text())
                hh, mm = [int(x) for x in parsed.split(':')]
                syncing['flag'] = True
                try:
                    h_row.set_value(hh)
                    m_row.set_value(mm)
                finally:
                    syncing['flag'] = False
            except ValueError:
                pass

        h_row.connect('notify::value', _from_spins)
        m_row.connect('notify::value', _from_spins)
        time_entry.connect('changed', _from_text)
        grp.add(h_row)
        grp.add(m_row)

        label_row = Adw.EntryRow(title='Alarm Label')
        label_row.set_text(existing['label'] if existing else 'Wake Up')
        grp.add(label_row)
        box.append(grp)

        # Repeat days selector
        rep_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        rep_panel.add_css_class('jos-panel')
        rep_hdr = Gtk.Label(label='Repeat Days (leave all unchecked for a one-time alarm)', xalign=0)
        rep_hdr.add_css_class('jos-muted')
        rep_panel.append(rep_hdr)

        day_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        cur_days = set(existing['days']) if existing else set()
        day_toggles = []
        for idx, dname in enumerate(DAY_LABELS):
            tb_btn = Gtk.ToggleButton(label=dname, active=(idx in cur_days))
            day_box.append(tb_btn)
            day_toggles.append(tb_btn)
        rep_panel.append(day_box)

        preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        def _set_days(sel):
            s = set(sel)
            for idx, b in enumerate(day_toggles):
                b.set_active(idx in s)

        for lbl, sel in [('Once', []), ('Weekdays', [0, 1, 2, 3, 4]), ('Weekends', [5, 6]), ('Every Day', [0, 1, 2, 3, 4, 5, 6])]:
            pb = Gtk.Button(label=lbl)
            pb.connect('clicked', lambda _b, s=sel: _set_days(s))
            preset_row.append(pb)
        rep_panel.append(preset_row)
        box.append(rep_panel)

        # Sound selector + preview
        snd_grp = Adw.PreferencesGroup(title='Alarm Sound')
        snd_ids = [k for k, _ in SOUND_CATALOG]
        snd_names = [v for _, v in SOUND_CATALOG]
        snd_row = Adw.ComboRow(title='Tone', model=Gtk.StringList.new(snd_names))
        cur_snd = existing['sound'] if existing and existing.get('sound') in snd_ids else 'classic'
        snd_row.set_selected(snd_ids.index(cur_snd))
        prev_btn = Gtk.Button(label='Preview', valign=Gtk.Align.CENTER, tooltip_text='Play sound preview')
        prev_btn.connect('clicked', lambda _b: threading.Thread(
            target=play_once_blocking,
            args=(snd_ids[snd_row.get_selected()], False),
            daemon=True,
        ).start())
        snd_row.add_suffix(prev_btn)
        snd_grp.add(snd_row)
        box.append(snd_grp)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_b = Gtk.Button(label='Cancel')
        cancel_b.connect('clicked', lambda _b: dlg.close())
        save_b = Gtk.Button(label='Save Alarm')
        save_b.add_css_class('suggested-action')

        def _on_save(_b):
            raw_t = time_entry.get_text().strip()
            if raw_t:
                try:
                    parsed = parse_clock_time_input(raw_t)
                    hh, mm = [int(x) for x in parsed.split(':')]
                except ValueError as exc:
                    self.toast(f'Invalid alarm time: {exc}')
                    return
            else:
                hh, mm = int(h_row.get_value()), int(m_row.get_value())
            lbl = label_row.get_text().strip() or 'Alarm'
            days = [i for i, b in enumerate(day_toggles) if b.get_active()]
            snd = snd_ids[snd_row.get_selected()]
            if existing is not None:
                existing['hour'] = hh
                existing['minute'] = mm
                existing['label'] = lbl
                existing['days'] = days
                existing['sound'] = snd
                existing['enabled'] = True
                existing['last_fired_key'] = ''
                self.toast(f'Updated alarm "{lbl}" ({self._format_alarm_time(hh, mm)})')
            else:
                self.alarms.append({
                    'id': uuid.uuid4().hex[:8],
                    'hour': hh,
                    'minute': mm,
                    'label': lbl,
                    'enabled': True,
                    'days': days,
                    'sound': snd,
                    'last_fired_key': '',
                })
                self.toast(f'Added alarm "{lbl}" ({self._format_alarm_time(hh, mm)})')
            self._save_alarms_file()
            self._rebuild_alarm_rows()
            dlg.close()

        save_b.connect('clicked', _on_save)
        btns.append(cancel_b)
        btns.append(save_b)
        box.append(btns)

        tb.set_content(Gtk.ScrolledWindow(child=box))
        dlg.set_content(tb)
        dlg.present()

    def _check_alarms_due(self, now: datetime.datetime):
        self._sync_alarms_from_disk(force=False)
        now_key = now.strftime('%Y-%m-%d %H:%M')
        wd = now.weekday()
        changed = False
        for al in self.alarms:
            if not al.get('enabled'):
                continue
            if int(al.get('hour', -1)) != now.hour or int(al.get('minute', -1)) != now.minute:
                continue
            days = al.get('days') or []
            if days and wd not in days:
                continue
            if al.get('last_fired_key') == now_key:
                continue
            al['last_fired_key'] = now_key
            changed = True
            spawn_alarm_alert([
                '--mode', 'alarm',
                '--alarm-id', al['id'],
                '--label', al['label'],
                '--time', f"{al['hour']:02d}:{al['minute']:02d}",
                '--sound', al.get('sound', 'classic'),
            ])
        if changed:
            self._save_alarms_file()

    # -----------------------------------------------------------------------
    # Tab 1: Clock
    # -----------------------------------------------------------------------
    def _build_clock_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        hero.add_css_class('jos-panel')
        hero.set_halign(Gtk.Align.FILL)

        self.clock_time_lbl = Gtk.Label(label='--:--:--')
        self.clock_time_lbl.add_css_class('jos-big-clock')
        self.clock_date_lbl = Gtk.Label(label='')
        self.clock_date_lbl.add_css_class('jos-big-date')
        self.clock_tz_lbl = Gtk.Label(label='')
        self.clock_tz_lbl.add_css_class('jos-muted')
        hero.append(self.clock_time_lbl)
        hero.append(self.clock_date_lbl)
        hero.append(self.clock_tz_lbl)
        box.append(hero)

        group = Adw.PreferencesGroup(
            title='Desktop Clock Display Settings',
            description='Changes apply immediately to both this window and the bottom-right desktop Clock widget.',
        )
        self.sw_24h = Adw.SwitchRow(title='Use 24-Hour Time Format', subtitle='Show 14:30 instead of 2:30 PM')
        self.sw_sec = Adw.SwitchRow(title='Show Seconds on Desktop Widget', subtitle='Display ticking seconds in the bottom-right card')
        if self.settings:
            self.settings.bind('clock-use-24h', self.sw_24h, 'active', Gio.SettingsBindFlags.DEFAULT)
            self.settings.bind('clock-show-seconds', self.sw_sec, 'active', Gio.SettingsBindFlags.DEFAULT)
        group.add(self.sw_24h)
        group.add(self.sw_sec)

        sys_row = Adw.ActionRow(
            title='System Date &amp; Time Settings',
            subtitle='Open GNOME Settings to adjust system time zone or NTP synchronization',
        )
        open_sys = Gtk.Button(label='Open GNOME Settings', valign=Gtk.Align.CENTER)
        open_sys.connect('clicked', lambda _b: subprocess.Popen(
            ['gnome-control-center', 'system', 'datetime'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        sys_row.add_suffix(open_sys)
        group.add(sys_row)
        box.append(group)

        clamp = Adw.Clamp(maximum_size=680, child=box)
        sc = Gtk.ScrolledWindow(child=clamp)
        return sc

    # -----------------------------------------------------------------------
    # Tab 2: Timer (Stopwatch — click time readout to type custom start offset)
    # -----------------------------------------------------------------------
    def _build_timer_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        panel.add_css_class('jos-panel')
        self.timer_entry = Gtk.Entry(
            text=fmt_hms(self._current_timer_sec(), True),
            xalign=0.5,
            tooltip_text='Click to type a manual time (e.g. 00:05:00, 12:30, 90s) and press Enter',
        )
        self.timer_entry.add_css_class('jos-big-clock')
        self.timer_entry.connect('activate', self._on_timer_entry_commit)

        t_focus = Gtk.EventControllerFocus()
        t_focus.connect('enter', self._on_timer_entry_focus_in)
        t_focus.connect('leave', self._on_timer_entry_focus_out)
        self.timer_entry.add_controller(t_focus)

        t_key = Gtk.EventControllerKey()
        t_key.connect('key-pressed', self._on_timer_entry_key)
        self.timer_entry.add_controller(t_key)
        panel.append(self.timer_entry)

        t_hint = Gtk.Label(label='Click time above to enter a time manually (HH:MM:SS, MM:SS, or 15m / 90s) • Enter to apply')
        t_hint.add_css_class('jos-muted')
        panel.append(t_hint)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        self.timer_start_btn = Gtk.Button(label='Start')
        self.timer_start_btn.add_css_class('suggested-action')
        self.timer_start_btn.connect('clicked', self._on_timer_toggle)

        self.timer_lap_btn = Gtk.Button(label='Lap')
        self.timer_lap_btn.connect('clicked', self._on_timer_lap)

        self.timer_reset_btn = Gtk.Button(label='Reset')
        self.timer_reset_btn.add_css_class('destructive-action')
        self.timer_reset_btn.connect('clicked', self._on_timer_reset)

        btns.append(self.timer_start_btn)
        btns.append(self.timer_lap_btn)
        btns.append(self.timer_reset_btn)
        panel.append(btns)
        box.append(panel)

        self.lap_group = Adw.PreferencesGroup(title='Laps', description='Recorded elapsed splits.')
        self.lap_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.lap_list.add_css_class('boxed-list')
        self.lap_group.add(self.lap_list)
        box.append(self.lap_group)

        self._update_timer_buttons()
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=680, child=box))

    def _on_timer_entry_focus_in(self, *_):
        self._timer_editing = True
        if self.timer_running:
            self.timer_elapsed = self._current_timer_sec()
            self.timer_running = False
            self._update_timer_buttons()
            self._persist_clock_state()
        GLib.idle_add(lambda: (self.timer_entry.select_region(0, -1), False)[1])

    def _on_timer_entry_focus_out(self, *_):
        if self._timer_editing:
            self._on_timer_entry_commit(silent_empty=True)

    def _on_timer_entry_key(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self._timer_editing = False
            self.timer_entry.set_text(fmt_hms(self._current_timer_sec(), True))
            self.timer_start_btn.grab_focus()
            return True
        return False

    def _on_timer_entry_commit(self, *_args, silent_empty=False):
        self._timer_editing = False
        raw = self.timer_entry.get_text().strip()
        if not raw and silent_empty:
            self.timer_entry.set_text(fmt_hms(self._current_timer_sec(), True))
            return
        try:
            secs = parse_duration_input(raw)
        except ValueError as exc:
            self.toast(f'Invalid time: {exc}')
            self.timer_entry.set_text(fmt_hms(self._current_timer_sec(), True))
            return
        self.timer_running = False
        self.timer_elapsed = max(0.0, secs)
        self.timer_entry.set_text(fmt_hms(self.timer_elapsed, True))
        self._update_timer_buttons()
        self._persist_clock_state()
        self.timer_start_btn.grab_focus()

    def _update_timer_buttons(self):
        if self.timer_running:
            self.timer_start_btn.set_label('Pause')
        elif self.timer_elapsed > 0:
            self.timer_start_btn.set_label('Resume')
        else:
            self.timer_start_btn.set_label('Start')
        self.timer_lap_btn.set_sensitive(self.timer_running)

    def _on_timer_toggle(self, *_):
        if self._timer_editing:
            self._on_timer_entry_commit(silent_empty=True)
        if self.timer_running:
            self.timer_elapsed = self._current_timer_sec()
            self.timer_running = False
        else:
            self.timer_started_mono = time.monotonic()
            self.timer_running = True
        self._update_timer_buttons()
        self._persist_clock_state()

    def _on_timer_lap(self, *_):
        elapsed = self._current_timer_sec()
        prev = self.timer_laps[-1] if self.timer_laps else 0.0
        split = elapsed - prev
        self.timer_laps.append(elapsed)
        row = Adw.ActionRow(
            title=f'Lap {len(self.timer_laps)}',
            subtitle=f'Total: {fmt_hms(elapsed, True)}   •   Split: +{fmt_hms(split, True)}',
        )
        self.lap_list.prepend(row)

    def _on_timer_reset(self, *_):
        self._timer_editing = False
        self.timer_running = False
        self.timer_elapsed = 0.0
        self.timer_laps.clear()
        while (child := self.lap_list.get_first_child()) is not None:
            self.lap_list.remove(child)
        self.timer_entry.set_text('00:00:00.0')
        self._update_timer_buttons()
        self._persist_clock_state()

    # -----------------------------------------------------------------------
    # Tab 3: Countdown (Zero default; click big time display to type duration)
    # -----------------------------------------------------------------------
    def _build_countdown_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        panel.add_css_class('jos-panel')
        self.cd_entry = Gtk.Entry(
            text=fmt_hms(self.cd_remaining),
            xalign=0.5,
            placeholder_text='00:00:00',
            tooltip_text='Click to type countdown duration (e.g. 00:10:00, 5:30, 15m, 90s) and press Enter',
        )
        self.cd_entry.add_css_class('jos-big-clock')
        self.cd_entry.connect('activate', self._on_cd_entry_commit)

        cd_focus = Gtk.EventControllerFocus()
        cd_focus.connect('enter', self._on_cd_entry_focus_in)
        cd_focus.connect('leave', self._on_cd_entry_focus_out)
        self.cd_entry.add_controller(cd_focus)

        cd_key = Gtk.EventControllerKey()
        cd_key.connect('key-pressed', self._on_cd_entry_key)
        self.cd_entry.add_controller(cd_key)
        panel.append(self.cd_entry)

        cd_hint = Gtk.Label(label='Click time above and type any duration (HH:MM:SS, MM:SS, 15m, 90s, 1h 5m) • Press Enter')
        cd_hint.add_css_class('jos-muted')
        panel.append(cd_hint)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        self.cd_start_btn = Gtk.Button(label='Start')
        self.cd_start_btn.add_css_class('suggested-action')
        self.cd_start_btn.connect('clicked', self._on_cd_toggle)
        self.cd_reset_btn = Gtk.Button(label='Reset')
        self.cd_reset_btn.add_css_class('destructive-action')
        self.cd_reset_btn.connect('clicked', self._on_cd_reset)
        btns.append(self.cd_start_btn)
        btns.append(self.cd_reset_btn)
        panel.append(btns)
        box.append(panel)

        cfg = Adw.PreferencesGroup(title='Countdown Configuration')
        self.cd_label_row = Adw.EntryRow(title='Countdown Label (optional)')
        self.cd_label_row.set_text(getattr(self, '_cd_saved_label', 'J_OS Countdown'))
        cfg.add(self.cd_label_row)

        init_whole = int(self.cd_initial)
        init_h = init_whole // 3600
        init_m = (init_whole % 3600) // 60
        init_s = init_whole % 60
        self.cd_h_row = Adw.SpinRow(title='Hours', adjustment=Gtk.Adjustment(lower=0, upper=99, step_increment=1, value=init_h))
        self.cd_m_row = Adw.SpinRow(title='Minutes', adjustment=Gtk.Adjustment(lower=0, upper=59, step_increment=1, value=init_m))
        self.cd_s_row = Adw.SpinRow(title='Seconds', adjustment=Gtk.Adjustment(lower=0, upper=59, step_increment=1, value=init_s))
        for r in (self.cd_h_row, self.cd_m_row, self.cd_s_row):
            r.connect('notify::value', self._on_cd_spin_changed)
            cfg.add(r)

        self.cd_notify_row = Adw.SwitchRow(
            title='Desktop Completion Notification',
            subtitle='Send a GNOME desktop alert when the countdown reaches 00:00:00',
            active=True,
        )
        self.cd_notify_row.connect('notify::active', lambda r, _p: setattr(self, 'cd_notify', r.get_active()))
        cfg.add(self.cd_notify_row)
        box.append(cfg)

        self._update_cd_buttons()
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=680, child=box))

    def _on_cd_entry_focus_in(self, *_):
        self._cd_editing = True
        if self.cd_running:
            self.cd_remaining = self._current_cd_sec()
            self.cd_running = False
            self._update_cd_buttons()
            self._persist_clock_state()
        GLib.idle_add(lambda: (self.cd_entry.select_region(0, -1), False)[1])

    def _on_cd_entry_focus_out(self, *_):
        if self._cd_editing:
            self._on_cd_entry_commit(silent_empty=True)

    def _on_cd_entry_key(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self._cd_editing = False
            self.cd_entry.set_text(fmt_hms(self.cd_remaining))
            self.cd_start_btn.grab_focus()
            return True
        return False

    def _on_cd_entry_commit(self, *_args, silent_empty=False):
        self._cd_editing = False
        raw = self.cd_entry.get_text().strip()
        if not raw and silent_empty:
            self.cd_entry.set_text(fmt_hms(self.cd_remaining))
            return
        try:
            secs = parse_duration_input(raw)
        except ValueError as exc:
            self.toast(f'Invalid duration: {exc}')
            self.cd_entry.set_text(fmt_hms(self.cd_remaining))
            return
        self._set_cd_duration(min(secs, 99 * 3600 + 59 * 60 + 59))
        self.cd_start_btn.grab_focus()

    def _set_cd_duration(self, total_sec):
        total_sec = max(0.0, float(total_sec))
        self.cd_running = False
        self.cd_initial = total_sec
        self.cd_remaining = total_sec
        h = int(total_sec) // 3600
        m = (int(total_sec) % 3600) // 60
        s = int(total_sec) % 60
        self._syncing_cd_inputs = True
        try:
            self.cd_h_row.set_value(min(99, h))
            self.cd_m_row.set_value(m)
            self.cd_s_row.set_value(s)
            self.cd_entry.set_text(fmt_hms(self.cd_remaining))
        finally:
            self._syncing_cd_inputs = False
        self._update_cd_buttons()
        self._persist_clock_state()

    def _on_cd_spin_changed(self, *_):
        if self.cd_running or self._syncing_cd_inputs:
            return
        total = int(self.cd_h_row.get_value()) * 3600 + int(self.cd_m_row.get_value()) * 60 + int(self.cd_s_row.get_value())
        self.cd_initial = float(total)
        self.cd_remaining = float(total)
        self.cd_entry.set_text(fmt_hms(self.cd_remaining))
        self._update_cd_buttons()
        self._persist_clock_state()

    def _update_cd_buttons(self):
        if self.cd_running:
            self.cd_start_btn.set_label('Pause')
        elif 0 < self.cd_remaining < self.cd_initial:
            self.cd_start_btn.set_label('Resume')
        else:
            self.cd_start_btn.set_label('Start')

    def _on_cd_toggle(self, *_):
        if self._cd_editing:
            self._on_cd_entry_commit(silent_empty=True)
        if self.cd_running:
            self.cd_remaining = self._current_cd_sec()
            self.cd_running = False
        else:
            if self.cd_remaining <= 0:
                self.cd_remaining = self.cd_initial
            if self.cd_remaining <= 0:
                self.toast('Click the time display above to type a countdown duration first.')
                self.cd_entry.grab_focus()
                return
            self.cd_started_mono = time.monotonic()
            self.cd_running = True
        self._update_cd_buttons()
        self._persist_clock_state()

    def _on_cd_reset(self, *_):
        self._cd_editing = False
        self.cd_running = False
        self.cd_remaining = self.cd_initial
        self.cd_entry.set_text(fmt_hms(self.cd_remaining))
        self._update_cd_buttons()
        self._persist_clock_state()

    # -----------------------------------------------------------------------
    # Tab 4: Calendar (Day / Week / Month views + CRUD + Reminders)
    # -----------------------------------------------------------------------
    def _build_calendar_tab(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        prev_btn = Gtk.Button(label='◀')
        prev_btn.connect('clicked', lambda _b: self._cal_navigate(-1))
        today_btn = Gtk.Button(label='Today')
        today_btn.connect('clicked', lambda _b: self._cal_go_today())
        next_btn = Gtk.Button(label='▶')
        next_btn.connect('clicked', lambda _b: self._cal_navigate(1))
        self.cal_period_lbl = Gtk.Label(label='', xalign=0, hexpand=True)
        self.cal_period_lbl.add_css_class('jos-title')

        self.view_btns = {}
        view_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        for mode, lbl in [('month', 'Month'), ('week', 'Week'), ('day', 'Day')]:
            b = Gtk.Button(label=lbl)
            b.connect('clicked', lambda _b, m=mode: self._set_cal_view(m))
            view_box.append(b)
            self.view_btns[mode] = b

        new_ev_btn = Gtk.Button(label='+ New Event')
        new_ev_btn.add_css_class('suggested-action')
        new_ev_btn.connect('clicked', lambda _b: self._open_event_dialog(None))

        sync_btn = Gtk.Button(icon_name='emblem-synchronizing-symbolic', tooltip_text='Sync Google Calendar')
        sync_btn.connect('clicked', lambda _b: self._run_gcal_sync_async())

        for w in (prev_btn, today_btn, next_btn, self.cal_period_lbl, view_box, sync_btn, new_ev_btn):
            bar.append(w)
        root.append(bar)

        split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True, hexpand=True)
        split.set_position(540)

        self.cal_canvas_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, vexpand=True)
        left_scroll = Gtk.ScrolledWindow(child=self.cal_canvas_box, hexpand=True, vexpand=True)
        split.set_start_child(left_scroll)

        # Right panel: events for selected date + clickable jump-to-date keyboard entry
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                        margin_start=10, hexpand=True, vexpand=True)
        day_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.cal_day_header = Gtk.Label(label='', xalign=0, hexpand=True)
        self.cal_day_header.add_css_class('jos-title')
        self.cal_date_jump = Gtk.Entry(
            text=self.cal_selected_date.isoformat(),
            width_chars=12,
            tooltip_text='Click and type a date (YYYY-MM-DD, MM/DD/YYYY, or today) and press Enter',
        )
        self.cal_date_jump.connect('activate', self._on_cal_date_jump)
        day_hdr_row.append(self.cal_day_header)
        day_hdr_row.append(self.cal_date_jump)
        right.append(day_hdr_row)

        self.cal_event_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.cal_event_list.add_css_class('boxed-list')
        right_scroll = Gtk.ScrolledWindow(child=self.cal_event_list, vexpand=True, hexpand=True)
        right.append(right_scroll)
        split.set_end_child(right)

        root.append(split)
        self._refresh_calendar_ui()
        return root

    def _set_cal_view(self, mode):
        self.cal_view_mode = mode
        self._refresh_calendar_ui()

    def _cal_go_today(self):
        self.cal_selected_date = datetime.date.today()
        self._refresh_calendar_ui()

    def _cal_navigate(self, delta):
        d = self.cal_selected_date
        if self.cal_view_mode == 'day':
            self.cal_selected_date = d + datetime.timedelta(days=delta)
        elif self.cal_view_mode == 'week':
            self.cal_selected_date = d + datetime.timedelta(days=7 * delta)
        else:
            m = d.month + delta
            y = d.year + (m - 1) // 12
            m = (m - 1) % 12 + 1
            last_day = calendar.monthrange(y, m)[1]
            self.cal_selected_date = datetime.date(y, m, min(d.day, last_day))
        self._refresh_calendar_ui()

    def _clear_box(self, box):
        while (c := box.get_first_child()) is not None:
            box.remove(c)

    def _refresh_calendar_ui(self):
        if not getattr(self, 'cal_canvas_box', None):
            return
        for mode, btn in self.view_btns.items():
            if mode == self.cal_view_mode:
                btn.add_css_class('suggested-action')
            else:
                btn.remove_css_class('suggested-action')

        self._clear_box(self.cal_canvas_box)
        d = self.cal_selected_date
        today = datetime.date.today()

        if self.cal_view_mode == 'month':
            self.cal_period_lbl.set_text(d.strftime('%B %Y'))
            cal_obj = calendar.Calendar(firstweekday=6)  # Sunday first
            weeks = cal_obj.monthdatescalendar(d.year, d.month)
            first_iso = weeks[0][0].isoformat() + 'T00:00:00'
            last_iso = weeks[-1][-1].isoformat() + 'T23:59:59'
            events = self.store.list_events(first_iso, last_iso)
            by_day = {}
            for ev in events:
                day_key = ev['start_iso'][:10] if ev.get('all_day') else parse_event_dt(ev['start_iso']).date().isoformat()
                by_day.setdefault(day_key, []).append(ev)

            grid = Gtk.Grid(row_spacing=6, column_spacing=6, column_homogeneous=True, row_homogeneous=False)
            for col, name in enumerate(['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']):
                hl = Gtk.Label(label=name)
                hl.add_css_class('jos-muted')
                grid.attach(hl, col, 0, 1, 1)

            for r_idx, week in enumerate(weeks, 1):
                for c_idx, day_dt in enumerate(week):
                    day_evs = by_day.get(day_dt.isoformat(), [])
                    cell_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                    num = Gtk.Label(label=str(day_dt.day), xalign=0)
                    cell_box.append(num)
                    for ev in day_evs[:2]:
                        el = Gtk.Label(label=f"• {ev['title'][:14]}", xalign=0)
                        el.add_css_class('jos-badge')
                        cell_box.append(el)
                    if len(day_evs) > 2:
                        more = Gtk.Label(label=f'+{len(day_evs) - 2} more', xalign=0)
                        more.add_css_class('jos-muted')
                        cell_box.append(more)

                    btn = Gtk.Button(child=cell_box)
                    btn.add_css_class('jos-cal-day')
                    if day_dt == today:
                        btn.add_css_class('jos-cal-day-today')
                    if day_dt == d:
                        btn.add_css_class('jos-cal-day-selected')
                    if day_dt.month != d.month:
                        btn.add_css_class('jos-cal-day-muted')
                    btn.connect('clicked', lambda _b, dt=day_dt: self._select_cal_date(dt))
                    grid.attach(btn, c_idx, r_idx, 1, 1)
            self.cal_canvas_box.append(grid)

        elif self.cal_view_mode == 'week':
            # Sunday-based week containing selected date
            days_since_sun = (d.weekday() + 1) % 7
            start_wk = d - datetime.timedelta(days=days_since_sun)
            end_wk = start_wk + datetime.timedelta(days=6)
            self.cal_period_lbl.set_text(f"{start_wk.strftime('%b %-d')} – {end_wk.strftime('%b %-d, %Y')}")
            events = self.store.list_events(start_wk.isoformat() + 'T00:00:00', end_wk.isoformat() + 'T23:59:59')
            by_day = {}
            for ev in events:
                day_key = ev['start_iso'][:10] if ev.get('all_day') else parse_event_dt(ev['start_iso']).date().isoformat()
                by_day.setdefault(day_key, []).append(ev)

            for offset in range(7):
                day_dt = start_wk + datetime.timedelta(days=offset)
                day_evs = by_day.get(day_dt.isoformat(), [])
                panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                panel.add_css_class('jos-panel')
                hdr = Gtk.Button(label=day_dt.strftime('%A, %b %-d') + ('  (Today)' if day_dt == today else ''))
                hdr.connect('clicked', lambda _b, dt=day_dt: self._select_cal_date(dt))
                panel.append(hdr)
                if not day_evs:
                    lbl = Gtk.Label(label='No events', xalign=0)
                    lbl.add_css_class('jos-muted')
                    panel.append(lbl)
                else:
                    for ev in day_evs:
                        t_part = 'All day' if ev['all_day'] else parse_event_dt(ev['start_iso']).strftime('%H:%M')
                        eb = Gtk.Button(label=f"{t_part}  —  {ev['title']}")
                        eb.connect('clicked', lambda _b, e=ev: self._open_event_dialog(e))
                        panel.append(eb)
                self.cal_canvas_box.append(panel)

        else:  # Day view
            self.cal_period_lbl.set_text(d.strftime('%A, %B %-d, %Y'))
            events = self.store.list_events(d.isoformat() + 'T00:00:00', d.isoformat() + 'T23:59:59')
            panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            panel.add_css_class('jos-panel')
            if not events:
                lbl = Gtk.Label(label='No events scheduled for this day. Click "+ New Event" to add one.', xalign=0, wrap=True)
                lbl.add_css_class('jos-muted')
                panel.append(lbl)
            else:
                for ev in events:
                    t_str = 'All Day' if ev['all_day'] else f"{parse_event_dt(ev['start_iso']).strftime('%H:%M')} – {parse_event_dt(ev['end_iso']).strftime('%H:%M')}"
                    sub_parts = [t_str]
                    if ev.get('location'):
                        sub_parts.append(f"📍 {ev['location']}")
                    if ev.get('reminder_minutes'):
                        sub_parts.append(f"🔔 {ev['reminder_minutes']}m before")
                    if ev.get('calendar_name'):
                        sub_parts.append(ev['calendar_name'])
                    row = Adw.ActionRow(
                        title=escape_markup(ev['title']),
                        subtitle=escape_markup('  •  '.join(sub_parts)),
                    )
                    edit_b = Gtk.Button(label='Edit', valign=Gtk.Align.CENTER)
                    edit_b.connect('clicked', lambda _b, e=ev: self._open_event_dialog(e))
                    row.add_suffix(edit_b)
                    panel.append(row)
            self.cal_canvas_box.append(panel)

        # Always refresh right-side day agenda panel
        self._refresh_day_sidebar()

    def _select_cal_date(self, day_dt):
        self.cal_selected_date = day_dt
        self._refresh_calendar_ui()

    def _on_cal_date_jump(self, entry):
        try:
            d = parse_date_input(entry.get_text())
            self.cal_selected_date = d
            self._refresh_calendar_ui()
        except ValueError:
            self.toast('Invalid date — type YYYY-MM-DD, MM/DD/YYYY, or "today".')
            entry.set_text(self.cal_selected_date.isoformat())

    def _refresh_day_sidebar(self):
        d = self.cal_selected_date
        self.cal_day_header.set_text(d.strftime('%A, %b %-d, %Y'))
        if getattr(self, 'cal_date_jump', None):
            self.cal_date_jump.set_text(d.isoformat())
        while (c := self.cal_event_list.get_first_child()) is not None:
            self.cal_event_list.remove(c)
        events = self.store.list_events(d.isoformat() + 'T00:00:00', d.isoformat() + 'T23:59:59')
        if not events:
            self.cal_event_list.append(Adw.ActionRow(
                title='No events on this date',
                subtitle='Click "+ New Event" to create a local or Google Calendar event',
            ))
            return
        for ev in events:
            t_str = 'All day' if ev['all_day'] else f"{parse_event_dt(ev['start_iso']).strftime('%H:%M')}–{parse_event_dt(ev['end_iso']).strftime('%H:%M')}"
            details = [t_str]
            if ev.get('location'):
                details.append(ev['location'])
            if ev.get('reminder_minutes'):
                details.append(f"Reminder {ev['reminder_minutes']}m")
            if ev.get('description'):
                details.append(ev['description'][:60])
            row = Adw.ActionRow(
                title=escape_markup(ev['title']),
                subtitle=escape_markup(' • '.join(details)),
            )
            can_write = (ev['source'] == 'local') or (ev['source'] == 'google' and ev.get('calendar_role') in ('owner', 'writer'))
            edit_btn = Gtk.Button(icon_name='document-edit-symbolic', valign=Gtk.Align.CENTER,
                                  tooltip_text='Edit Event' if can_write else 'View Event (read-only)')
            edit_btn.connect('clicked', lambda _b, e=ev: self._open_event_dialog(e))
            row.add_suffix(edit_btn)
            if can_write:
                del_btn = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Delete Event')
                del_btn.add_css_class('destructive-action')
                del_btn.connect('clicked', lambda _b, e=ev: self._delete_event(e))
                row.add_suffix(del_btn)
            self.cal_event_list.append(row)

    def _open_event_dialog(self, existing):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=460, default_height=520,
                         title='Edit Event' if existing else 'New Calendar Event')
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tb.add_top_bar(hb)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        grp = Adw.PreferencesGroup()

        title_row = Adw.EntryRow(title='Title')
        title_row.set_text(existing['title'] if existing else '')
        grp.add(title_row)

        date_str = (
            existing['start_iso'][:10]
            if (existing and existing.get('all_day'))
            else (parse_event_dt(existing['start_iso']).date().isoformat() if existing else self.cal_selected_date.isoformat())
        )
        date_row = Adw.EntryRow(title='Date (YYYY-MM-DD)')
        date_row.set_text(date_str)
        grp.add(date_row)

        all_day_row = Adw.SwitchRow(title='All-Day Event', active=bool(existing['all_day']) if existing else False)
        grp.add(all_day_row)

        start_row = Adw.EntryRow(title='Start Time (e.g. 09:00 or 2:30 PM)')
        start_row.set_text(parse_event_dt(existing['start_iso']).strftime('%H:%M') if (existing and not existing['all_day']) else '09:00')
        end_row = Adw.EntryRow(title='End Time (e.g. 10:00 or 3:30 PM)')
        end_row.set_text(parse_event_dt(existing['end_iso']).strftime('%H:%M') if (existing and not existing['all_day']) else '10:00')
        grp.add(start_row)
        grp.add(end_row)

        loc_row = Adw.EntryRow(title='Location')
        loc_row.set_text(existing.get('location', '') if existing else '')
        grp.add(loc_row)

        desc_row = Adw.EntryRow(title='Details / Notes')
        desc_row.set_text(existing.get('description', '') if existing else '')
        grp.add(desc_row)

        rem_opts = [0, 5, 10, 15, 30, 60]
        rem_labels = ['No reminder', '5 minutes before', '10 minutes before', '15 minutes before', '30 minutes before', '1 hour before']
        rem_row = Adw.ComboRow(title='Reminder', model=Gtk.StringList.new(rem_labels))
        cur_rem = int(existing.get('reminder_minutes', 0)) if existing else 15
        rem_row.set_selected(rem_opts.index(cur_rem) if cur_rem in rem_opts else 0)
        grp.add(rem_row)

        # Target calendar selector (writable calendars for creation, plus existing calendar when viewing/editing)
        all_cals = self.store.list_calendars()
        cals = [c for c in all_cals if c['source'] == 'local' or c['access_role'] in ('owner', 'writer')]
        if existing and not any(c['calendar_id'] == existing['calendar_id'] for c in cals):
            match_cal = next((c for c in all_cals if c['calendar_id'] == existing['calendar_id']), None)
            cals.append(match_cal or {
                'calendar_id': existing['calendar_id'],
                'source': existing.get('source', 'google-ical'),
                'summary': existing.get('calendar_name') or existing['calendar_id'],
            })
        if not cals:
            cals = [{'calendar_id': 'local', 'source': 'local', 'summary': 'Local J_OS Calendar'}]
        cal_row = Adw.ComboRow(
            title='Calendar',
            model=Gtk.StringList.new([f"{c['summary']} ({c['source']})" for c in cals]),
        )
        if existing:
            idx = next((i for i, c in enumerate(cals) if c['calendar_id'] == existing['calendar_id']), 0)
            cal_row.set_selected(idx)
            cal_row.set_sensitive(False)
        grp.add(cal_row)
        box.append(grp)

        read_only = bool(existing and existing['source'] in ('google', 'google-ical') and existing.get('calendar_role') not in ('owner', 'writer'))
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_b = Gtk.Button(label='Close' if read_only else 'Cancel')
        cancel_b.connect('clicked', lambda _b: dlg.close())
        btn_row.append(cancel_b)

        if not read_only:
            save_b = Gtk.Button(label='Save Event')
            save_b.add_css_class('suggested-action')

            def on_save(_btn):
                title = title_row.get_text().strip()
                if not title:
                    self.toast('Event title is required.')
                    return
                try:
                    d_parsed = parse_date_input(date_row.get_text().strip())
                except ValueError:
                    self.toast('Invalid date — use YYYY-MM-DD or MM/DD/YYYY.')
                    return
                all_day = all_day_row.get_active()
                if all_day:
                    s_iso = f'{d_parsed.isoformat()}T00:00:00'
                    e_iso = f'{d_parsed.isoformat()}T23:59:59'
                else:
                    try:
                        s_t = parse_clock_time_input(start_row.get_text().strip() or '09:00')
                        e_t = parse_clock_time_input(end_row.get_text().strip() or '10:00')
                    except ValueError as exc:
                        self.toast(f'Invalid time: {exc}')
                        return
                    s_iso = f'{d_parsed.isoformat()}T{s_t}:00'
                    e_iso = f'{d_parsed.isoformat()}T{e_t}:00'
                    if e_iso < s_iso:
                        self.toast('End time must be the same as or after start time.')
                        return
                rem_min = rem_opts[rem_row.get_selected()]
                loc = loc_row.get_text().strip()
                desc = desc_row.get_text().strip()
                target_cal = cals[cal_row.get_selected()]

                if existing:
                    if existing['source'] == 'google' and existing.get('google_event_id'):
                        save_b.set_sensitive(False)

                        def _upd_worker():
                            try:
                                upd = self.gcal.push_update_event(
                                    existing['calendar_id'], existing['google_event_id'],
                                    title=title, start_iso=s_iso, end_iso=e_iso,
                                    all_day=all_day, description=desc, location=loc, reminder_minutes=rem_min,
                                )
                                GLib.idle_add(_on_upd_done, True, upd)
                            except Exception as exc:
                                GLib.idle_add(_on_upd_done, False, str(exc))

                        def _on_upd_done(ok, payload):
                            save_b.set_sensitive(True)
                            if not ok:
                                self.toast(f'Google Calendar update failed: {payload}')
                                return False
                            self.store.update_event(
                                existing['id'], title=title, start_iso=s_iso, end_iso=e_iso,
                                all_day=all_day, description=desc, location=loc, reminder_minutes=rem_min,
                                etag=payload.get('etag', ''),
                            )
                            self.toast(f'Updated "{title}"')
                            dlg.close()
                            self.cal_selected_date = d_parsed
                            self._refresh_calendar_ui()
                            return False

                        threading.Thread(target=_upd_worker, daemon=True).start()
                        return
                    else:
                        self.store.update_event(
                            existing['id'], title=title, start_iso=s_iso, end_iso=e_iso,
                            all_day=all_day, description=desc, location=loc, reminder_minutes=rem_min,
                        )
                    self.toast(f'Updated "{title}"')
                else:
                    if target_cal['source'] == 'google':
                        save_b.set_sensitive(False)

                        def _cre_worker():
                            try:
                                created = self.gcal.push_create_event(
                                    target_cal['calendar_id'],
                                    title=title, start_iso=s_iso, end_iso=e_iso,
                                    all_day=all_day, description=desc, location=loc, reminder_minutes=rem_min,
                                )
                                GLib.idle_add(_on_cre_done, True, created)
                            except Exception as exc:
                                GLib.idle_add(_on_cre_done, False, str(exc))

                        def _on_cre_done(ok, payload):
                            save_b.set_sensitive(True)
                            if not ok:
                                self.toast(f'Google Calendar create failed: {payload}')
                                return False
                            self.store.upsert_google_event(target_cal['calendar_id'], payload)
                            self.toast(f'Created "{title}"')
                            dlg.close()
                            self.cal_selected_date = d_parsed
                            self._refresh_calendar_ui()
                            return False

                        threading.Thread(target=_cre_worker, daemon=True).start()
                        return
                    else:
                        self.store.create_event(
                            title=title, start_iso=s_iso, end_iso=e_iso, all_day=all_day,
                            description=desc, location=loc, reminder_minutes=rem_min,
                            calendar_id='local', source='local',
                        )
                    self.toast(f'Created "{title}"')
                dlg.close()
                self.cal_selected_date = d_parsed
                self._refresh_calendar_ui()

            save_b.connect('clicked', on_save)
            btn_row.append(save_b)

        box.append(btn_row)
        tb.set_content(Gtk.ScrolledWindow(child=box))
        dlg.set_content(tb)
        dlg.present()

    def _delete_event(self, ev):
        if ev['source'] == 'google' and ev.get('google_event_id'):
            def _del_worker():
                try:
                    self.gcal.push_delete_event(ev['calendar_id'], ev['google_event_id'])
                    GLib.idle_add(_on_del_done, True, '')
                except Exception as exc:
                    GLib.idle_add(_on_del_done, False, str(exc))

            def _on_del_done(ok, err):
                if not ok:
                    self.toast(f'Google delete failed: {err}')
                    return False
                self.store.delete_event(ev['id'])
                self.toast(f"Deleted \"{ev['title']}\"")
                self._refresh_calendar_ui()
                return False

            threading.Thread(target=_del_worker, daemon=True).start()
            return
        self.store.delete_event(ev['id'])
        self.toast(f"Deleted \"{ev['title']}\"")
        self._refresh_calendar_ui()

    def _check_reminders(self):
        if not self.win:
            return False
        now = datetime.datetime.now()
        today = now.date().isoformat()
        for ev in self.store.list_events(today + 'T00:00:00', today + 'T23:59:59'):
            rem = int(ev.get('reminder_minutes') or 0)
            if rem <= 0 or ev['all_day']:
                continue
            key = (ev['id'], ev['start_iso'])
            if key in self.fired_reminders:
                continue
            ev_dt = parse_event_dt(ev['start_iso'])
            delta_min = (ev_dt - now).total_seconds() / 60.0
            if 0 <= delta_min <= rem:
                self.fired_reminders.add(key)
                send_desktop_notification(
                    f"Upcoming Event: {ev['title']}",
                    f"Starts at {ev_dt.strftime('%H:%M')} ({int(round(delta_min))}m away)",
                )
        return True

    # -----------------------------------------------------------------------
    # Tab 5: World Clock (zoneinfo IANA database + city search)
    # -----------------------------------------------------------------------
    def _build_world_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                      margin_top=20, margin_bottom=20, margin_start=20, margin_end=20)

        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.world_search = Gtk.SearchEntry(placeholder_text='Search city or IANA time zone (e.g. Tokyo, London, America/Chicago)…', hexpand=True)
        self.world_search.connect('search-changed', self._on_world_search)
        search_row.append(self.world_search)
        box.append(search_row)

        self.world_results_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.world_results_list.add_css_class('boxed-list')
        self.world_results_list.set_visible(False)
        box.append(self.world_results_list)

        saved_group = Adw.PreferencesGroup(
            title='Saved World Clocks',
            description='Live local times calculated from system IANA tzdata (zoneinfo).',
        )
        self.world_saved_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.world_saved_list.add_css_class('boxed-list')
        saved_group.add(self.world_saved_list)
        box.append(saved_group)

        self.world_rows = []
        self._rebuild_world_rows()
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=720, child=box))

    def _on_world_search(self, entry):
        q = entry.get_text().strip().lower()
        while (c := self.world_results_list.get_first_child()) is not None:
            self.world_results_list.remove(c)
        if len(q) < 2:
            self.world_results_list.set_visible(False)
            return
        matches = [item for item in ZONE_CATALOG if q in item[0].lower() or q in item[1].lower()][:8]
        if not matches:
            self.world_results_list.set_visible(False)
            return
        for label, tz in matches:
            row = Adw.ActionRow(title=escape_markup(label), subtitle=escape_markup(tz))
            add_b = Gtk.Button(label='Add', valign=Gtk.Align.CENTER)
            add_b.add_css_class('suggested-action')
            add_b.connect('clicked', lambda _b, l=label, z=tz: self._add_world_clock(l, z))
            row.add_suffix(add_b)
            self.world_results_list.append(row)
        self.world_results_list.set_visible(True)

    def _add_world_clock(self, label, tz):
        if any(w['tz'] == tz and w['label'] == label for w in self.world_clocks):
            self.toast(f'{label} is already saved.')
            return
        self.world_clocks.append({'label': label, 'tz': tz})
        save_json_atomic(WORLD_PATH, self.world_clocks)
        self.world_search.set_text('')
        self.world_results_list.set_visible(False)
        self._rebuild_world_rows()
        self.toast(f'Added {label}')

    def _remove_world_clock(self, idx):
        if 0 <= idx < len(self.world_clocks):
            removed = self.world_clocks.pop(idx)
            save_json_atomic(WORLD_PATH, self.world_clocks)
            self._rebuild_world_rows()
            self.toast(f"Removed {removed['label']}")

    def _rebuild_world_rows(self):
        while (c := self.world_saved_list.get_first_child()) is not None:
            self.world_saved_list.remove(c)
        self.world_rows.clear()
        if not self.world_clocks:
            self.world_saved_list.append(Adw.ActionRow(title='No world clocks saved', subtitle='Search above to add cities or time zones'))
            return
        for idx, item in enumerate(self.world_clocks):
            row = Adw.ActionRow(title=escape_markup(item['label']), subtitle=escape_markup(item['tz']))
            time_lbl = Gtk.Label(label='--:--', valign=Gtk.Align.CENTER)
            time_lbl.add_css_class('jos-title')
            time_lbl.add_css_class('jos-mono')
            del_btn = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Remove')
            del_btn.connect('clicked', lambda _b, i=idx: self._remove_world_clock(i))
            row.add_suffix(time_lbl)
            row.add_suffix(del_btn)
            self.world_saved_list.append(row)
            self.world_rows.append((item, row, time_lbl))
        self._update_world_times()

    def _update_world_times(self):
        use24 = bool(self.settings.get_boolean('clock-use-24h')) if self.settings else False
        local_today = datetime.date.today()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        for item, row, lbl in self.world_rows:
            try:
                z = ZoneInfo(item['tz'])
                dt = now_utc.astimezone(z)
                day_diff = (dt.date() - local_today).days
                rel = 'Today' if day_diff == 0 else ('Tomorrow' if day_diff == 1 else ('Yesterday' if day_diff == -1 else dt.strftime('%b %-d')))
                t_fmt = '%H:%M:%S' if use24 else '%I:%M:%S %p'
                t_str = dt.strftime(t_fmt).lstrip('0') if not use24 else dt.strftime(t_fmt)
                lbl.set_label(t_str)
                off = dt.strftime('%z')
                off_fmt = f'UTC{off[:3]}:{off[3:]}' if len(off) == 5 else 'UTC'
                row.set_subtitle(escape_markup(f"{item['tz']}  •  {rel}  •  {off_fmt} ({dt.tzname()})"))
            except Exception as exc:
                lbl.set_label('ERR')
                row.set_subtitle(escape_markup(str(exc)))

    # -----------------------------------------------------------------------
    # Tab 6: Google Calendar Sync (Primary: Secret iCal URL + Optional OAuth)
    # -----------------------------------------------------------------------
    def _build_gcal_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=20, margin_bottom=20, margin_start=20, margin_end=20)

        status_group = Adw.PreferencesGroup(
            title='Google Calendar Sync (Secret iCal Address)',
            description=(
                'Connect your private Google Calendar directly using Google Calendar\'s built-in '
                '"Secret address in iCal format" (.ics) — no Google Cloud project or OAuth tokens required. '
                'Your secret URL is stored encrypted in GNOME Keyring, never in source code.'
            ),
        )
        self.gcal_account_row = Adw.ActionRow(title='Sync Status', subtitle='Not connected')
        self.gcal_sync_status_row = Adw.ActionRow(title='Last Sync', subtitle='Never synced')
        status_group.add(self.gcal_account_row)
        status_group.add(self.gcal_sync_status_row)
        box.append(status_group)

        # Primary 3-step Secret iCal workflow
        ical_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        ical_panel.add_css_class('jos-panel')

        step_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        open_gcal_btn = Gtk.Button(label='1. Open Google Calendar Settings in Chrome')
        open_gcal_btn.set_hexpand(True)
        open_gcal_btn.connect(
            'clicked',
            lambda _b: (
                open_in_chrome('https://calendar.google.com/calendar/u/0/r/settings'),
                self.toast('Opened Google Calendar Settings in Chrome — copy "Secret address in iCal format"'),
            ),
        )
        step_bar.append(open_gcal_btn)
        ical_panel.append(step_bar)

        step_hint = Gtk.Label(
            label='In Chrome: click your calendar on the left → scroll to "Secret address in iCal format" → click the copy icon, then paste below.',
            xalign=0,
            wrap=True,
        )
        step_hint.add_css_class('jos-muted')
        ical_panel.append(step_hint)

        ical_grp = Adw.PreferencesGroup()
        self.gcal_ical_url_row = Adw.PasswordEntryRow(title='2. Secret iCal Address (https://calendar.google.com/calendar/ical/.../basic.ics)')
        paste_btn = Gtk.Button(label='Paste', valign=Gtk.Align.CENTER, tooltip_text='Paste Secret iCal URL from clipboard')
        paste_btn.connect('clicked', self._on_paste_ical_url)
        self.gcal_ical_url_row.add_suffix(paste_btn)
        ical_grp.add(self.gcal_ical_url_row)

        self.gcal_ical_name_row = Adw.EntryRow(title='Calendar Name (optional — auto-detected from Google)')
        ical_grp.add(self.gcal_ical_name_row)
        ical_panel.append(ical_grp)

        ical_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.gcal_ical_connect_btn = Gtk.Button(label='3. Connect & Sync Secret iCal URL')
        self.gcal_ical_connect_btn.add_css_class('suggested-action')
        self.gcal_ical_connect_btn.set_hexpand(True)
        self.gcal_ical_connect_btn.connect('clicked', self._on_connect_ical_feed)

        self.gcal_sync_btn = Gtk.Button(label='Sync Now')
        self.gcal_sync_btn.connect('clicked', lambda _b: self._run_gcal_sync_async())

        self.gcal_disc_btn = Gtk.Button(label='Disconnect All')
        self.gcal_disc_btn.add_css_class('destructive-action')
        self.gcal_disc_btn.connect('clicked', self._on_gcal_disconnect)

        for b in (self.gcal_ical_connect_btn, self.gcal_sync_btn, self.gcal_disc_btn):
            ical_btns.append(b)
        ical_panel.append(ical_btns)
        box.append(ical_panel)

        self.gcal_cals_group = Adw.PreferencesGroup(
            title='Synchronized Google Calendars',
            description='Toggle which synced Google calendars appear in your J_OS Calendar, or remove individual feeds.',
        )
        self.gcal_cals_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.gcal_cals_list.add_css_class('boxed-list')
        self.gcal_cals_group.add(self.gcal_cals_list)
        box.append(self.gcal_cals_group)

        # Collapsible Advanced section for optional two-way OAuth 2.0 (PKCE)
        adv_group = Adw.PreferencesGroup(title='Advanced (Optional)')
        adv_exp = Adw.ExpanderRow(
            title='Two-Way OAuth 2.0 Sync (Create/Edit/Delete on Google)',
            subtitle='Optional — only needed if you want to push new/edited events back to Google Calendar',
        )

        self.gcal_client_id_row = Adw.EntryRow(title='Google Desktop OAuth Client ID')
        self.gcal_client_sec_row = Adw.PasswordEntryRow(title='Optional Client Secret')
        adv_exp.add_row(self.gcal_client_id_row)
        adv_exp.add_row(self.gcal_client_sec_row)

        oauth_action_row = Adw.ActionRow(title='OAuth Actions')
        oauth_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        self.gcal_chrome_setup_btn = Gtk.Button(label='Open Chrome OAuth Setup')
        self.gcal_chrome_setup_btn.connect('clicked', self._on_gcal_open_chrome_setup)
        self.gcal_cancel_watch_btn = Gtk.Button(label='Stop Watch')
        self.gcal_cancel_watch_btn.set_visible(False)
        self.gcal_cancel_watch_btn.connect('clicked', lambda _b: self._stop_gcal_download_watch(notify=True))
        load_json_btn = Gtk.Button(label='Import JSON…')
        load_json_btn.connect('clicked', self._on_import_gcal_json)
        self.gcal_auth_btn = Gtk.Button(label='Authorize')
        self.gcal_auth_btn.connect('clicked', self._on_gcal_authorize)
        for b in (self.gcal_chrome_setup_btn, self.gcal_cancel_watch_btn, load_json_btn, self.gcal_auth_btn):
            oauth_btns.append(b)
        oauth_action_row.add_suffix(oauth_btns)
        adv_exp.add_row(oauth_action_row)

        self.gcal_chrome_hint = Gtk.Label(
            label='Secret iCal sync above is recommended for one-step read sync. Use OAuth only if you need two-way write access.',
            xalign=0,
            wrap=True,
            margin_top=6, margin_bottom=6, margin_start=12, margin_end=12,
        )
        self.gcal_chrome_hint.add_css_class('jos-muted')
        adv_exp.add_row(self.gcal_chrome_hint)
        adv_group.add(adv_exp)
        box.append(adv_group)

        self._refresh_gcal_ui()
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=740, child=box))

    def _on_paste_ical_url(self, *_):
        clip = Gdk.Display.get_default().get_clipboard()

        def _done(c, res):
            try:
                txt = (c.read_text_finish(res) or '').strip()
                if txt:
                    self.gcal_ical_url_row.set_text(txt)
                    self.toast('Pasted Secret iCal URL from clipboard.')
                else:
                    self.toast('Clipboard is empty.')
            except Exception as exc:
                self.toast(f'Could not read clipboard: {exc}')

        clip.read_text_async(None, _done)

    def _on_connect_ical_feed(self, *_):
        url = self.gcal_ical_url_row.get_text().strip()
        name = self.gcal_ical_name_row.get_text().strip()
        if not url:
            self.toast('Paste your Google Calendar "Secret address in iCal format" (.ics URL) first.')
            return
        self.gcal_ical_connect_btn.set_sensitive(False)
        self.gcal_sync_status_row.set_subtitle('Fetching &amp; parsing Google Calendar iCal feed…')

        def worker():
            try:
                res = self.gcal.add_ical_feed(url, name=name)
                GLib.idle_add(self._on_ical_connect_done, True, res)
            except Exception as exc:
                GLib.idle_add(self._on_ical_connect_done, False, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ical_connect_done(self, ok, payload):
        self.gcal_ical_connect_btn.set_sensitive(True)
        if ok:
            self.gcal_ical_url_row.set_text('')
            self.gcal_ical_name_row.set_text('')
            self.toast(payload['status'])
            self._refresh_gcal_ui()
            self._refresh_calendar_ui()
        else:
            self.gcal_sync_status_row.set_subtitle(escape_markup(f'iCal sync error: {payload}'))
            self.toast(f'Could not connect iCal feed: {payload}')
        return False

    def _on_remove_ical_feed(self, cal_id, summary):
        self.gcal.remove_ical_feed(cal_id)
        self.toast(f'Removed Google iCal feed "{summary}".')
        self._refresh_gcal_ui()
        self._refresh_calendar_ui()

    def _maybe_auto_sync_gcal(self):
        if not self.win:
            return False
        if not self.gcal.is_connected():
            return True
        if self.settings and not self.settings.get_boolean('gcal-sync-enabled'):
            return True
        interval_min = int(self.settings.get_int('gcal-sync-interval-minutes')) if self.settings else 15
        interval_sec = max(300, interval_min * 60)
        if time.monotonic() - self._last_auto_sync_mono >= interval_sec:
            self._run_gcal_sync_async(silent=True)
        return True

    def _refresh_gcal_ui(self):
        if not getattr(self, 'gcal_account_row', None):
            return
        cid, has_sec, email = self.gcal.get_client_config()
        if cid and not self.gcal_client_id_row.get_text().strip():
            self.gcal_client_id_row.set_text(cid)
        ical_feeds = self.gcal.list_ical_feeds()
        oauth_ok = self.gcal.is_oauth_connected()
        connected = bool(ical_feeds) or oauth_ok

        parts = []
        if ical_feeds:
            parts.append(f'{len(ical_feeds)} Secret iCal feed(s)')
        if oauth_ok:
            parts.append('OAuth 2.0')
        if connected:
            who = f'{email} • ' if email else ''
            self.gcal_account_row.set_subtitle(
                escape_markup(f'Connected: {who}{" + ".join(parts)} (stored in GNOME Keyring)')
            )
        else:
            self.gcal_account_row.set_subtitle('Not connected — paste your Google Secret iCal address below')

        st_txt = (self.settings.get_string('gcal-last-sync-status') if self.settings else '') or 'Not synced yet'
        self.gcal_sync_status_row.set_subtitle(escape_markup(st_txt))
        self.gcal_sync_btn.set_sensitive(connected)
        self.gcal_disc_btn.set_sensitive(connected)

        while (c := self.gcal_cals_list.get_first_child()) is not None:
            self.gcal_cals_list.remove(c)
        g_cals = [c for c in self.store.list_calendars() if c['source'] in ('google', 'google-ical')]
        if not g_cals:
            self.gcal_cals_list.append(Adw.ActionRow(
                title='No Google calendars connected yet',
                subtitle='Open Google Calendar Settings in Chrome, copy your Secret iCal address, and click Connect &amp; Sync above',
            ))
            return
        feed_meta = {f['calendar_id']: f for f in ical_feeds}
        for cal in g_cals:
            if cal['source'] == 'google-ical':
                meta = feed_meta.get(cal['calendar_id'], {})
                sub = f"Secret iCal • {meta.get('masked_url', 'Google Calendar .ics')}"
            else:
                sub = f"{cal['calendar_id']}  •  OAuth Role: {cal['access_role']}"
            sw = Adw.SwitchRow(
                title=escape_markup(cal['summary']),
                subtitle=escape_markup(sub),
                active=bool(cal['selected']),
            )
            sw.connect('notify::active', lambda r, _p, cid=cal['calendar_id']: self._on_toggle_cal_selected(cid, r.get_active()))
            if cal['source'] == 'google-ical':
                rm_btn = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Remove iCal Feed')
                rm_btn.add_css_class('destructive-action')
                rm_btn.connect('clicked', lambda _b, cid=cal['calendar_id'], s=cal['summary']: self._on_remove_ical_feed(cid, s))
                sw.add_suffix(rm_btn)
            self.gcal_cals_list.append(sw)

    def _on_toggle_cal_selected(self, cal_id, selected):
        self.store.set_calendar_selected(cal_id, selected)
        self._refresh_calendar_ui()

    def _stop_gcal_download_watch(self, notify=False):
        if self._gcal_watch_source:
            GLib.source_remove(self._gcal_watch_source)
            self._gcal_watch_source = 0
        if getattr(self, 'gcal_cancel_watch_btn', None):
            self.gcal_cancel_watch_btn.set_visible(False)
        if notify:
            self.toast('Stopped watching ~/Downloads for OAuth JSON.')

    def _on_gcal_open_chrome_setup(self, *_):
        # 1. If a Client ID is already entered/saved, open Chrome directly to Google sign-in & token exchange
        cid = self.gcal_client_id_row.get_text().strip()
        if cid:
            self._on_gcal_authorize()
            return

        # 2. Check if a Google OAuth client_secret*.json is already in ~/Downloads or ~/.local/share/j-os
        existing_json = find_downloaded_oauth_json()
        if existing_json:
            try:
                cid, csec = parse_google_client_json(existing_json)
                self.gcal_client_id_row.set_text(cid)
                self.gcal_client_sec_row.set_text(csec)
                self.gcal.save_client_config(cid, csec)
                self.toast(f'Auto-imported {os.path.basename(existing_json)} — opening Chrome to sign in…')
                self._refresh_gcal_ui()
                self._on_gcal_authorize()
                return
            except Exception as exc:
                self.toast(f'Found JSON but failed to parse: {exc}')

        # 3. No client_secret.json yet -> open Chrome to Google Cloud Calendar API + Desktop OAuth creation
        #    and automatically watch ~/Downloads so downloading the JSON immediately triggers Chrome OAuth!
        open_in_chrome(
            'https://console.cloud.google.com/apis/library/calendar-json.googleapis.com',
            'https://console.cloud.google.com/apis/credentials/oauthclient',
        )
        self._gcal_watch_since = time.time() - 5.0
        self._stop_gcal_download_watch()
        self.gcal_cancel_watch_btn.set_visible(True)
        self.gcal_sync_status_row.set_subtitle(
            escape_markup('Chrome opened to Google Cloud Console — enable Calendar API, create Desktop OAuth Client & click Download JSON (watching ~/Downloads…)')
        )
        self.gcal_chrome_hint.set_label(
            'In Chrome: 1) Enable Google Calendar API on tab 1.  2) On tab 2 create Application type = "Desktop app" and click "Download JSON".  '
            'J_OS is watching ~/Downloads and will automatically import the JSON and open Google sign-in to mint your OAuth tokens.'
        )
        self.toast('Opened Google Chrome — watching ~/Downloads for client_secret*.json…')
        self._gcal_watch_source = GLib.timeout_add(1500, self._poll_gcal_download)

    def _poll_gcal_download(self):
        if not self.win:
            self._gcal_watch_source = 0
            return False
        found = find_downloaded_oauth_json(min_mtime=self._gcal_watch_since)
        if not found:
            return True
        self._stop_gcal_download_watch()
        try:
            cid, csec = parse_google_client_json(found)
            self.gcal_client_id_row.set_text(cid)
            self.gcal_client_sec_row.set_text(csec)
            self.gcal.save_client_config(cid, csec)
            self._refresh_gcal_ui()
            self.toast(f'Imported {os.path.basename(found)}! Launching Chrome to fetch Google account & OAuth tokens…')
            self._on_gcal_authorize()
        except Exception as exc:
            self.toast(f'Auto-import failed: {exc}')
        return False

    def _on_import_gcal_json(self, *_):
        dlg = Gtk.FileDialog(title='Select Google Desktop OAuth JSON')

        def on_open(d, res):
            try:
                f = d.open_finish(res)
                path = f.get_path()
                cid, csec = parse_google_client_json(path)
                self.gcal_client_id_row.set_text(cid)
                self.gcal_client_sec_row.set_text(csec)
                backend = self.gcal.save_client_config(cid, csec)
                self.toast(f'Loaded OAuth client config ({backend}). Click Authorize Google Account.')
                self._refresh_gcal_ui()
            except Exception as exc:
                if 'Dismissed' not in str(exc):
                    self.toast(f'Could not import JSON: {exc}')

        dlg.open(self.win, None, on_open)

    def _on_gcal_authorize(self, *_):
        cid = self.gcal_client_id_row.get_text().strip()
        csec = self.gcal_client_sec_row.get_text().strip()
        if not cid:
            self.toast('Enter a Google Desktop OAuth Client ID or import client_secret.json first.')
            return
        self.gcal.save_client_config(cid, csec)
        self.gcal_auth_btn.set_sensitive(False)
        self.gcal_sync_status_row.set_subtitle('Waiting for browser OAuth sign-in…')

        def worker():
            try:
                res = self.gcal.authorize_interactive()
                GLib.idle_add(self._on_gcal_auth_done, True, res)
            except Exception as exc:
                GLib.idle_add(self._on_gcal_auth_done, False, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_gcal_auth_done(self, ok, payload):
        self.gcal_auth_btn.set_sensitive(True)
        if ok:
            self.toast(f"Connected {payload.get('email') or 'Google account'} — starting initial sync…")
            self._refresh_gcal_ui()
            self._run_gcal_sync_async()
        else:
            self.gcal_sync_status_row.set_subtitle(escape_markup(f'Authorization error: {payload}'))
            self.toast(f'Authorization failed: {payload}')
        return False

    def _run_gcal_sync_async(self, silent=False):
        if not self.gcal.is_connected():
            if not silent:
                self.toast('Google Calendar is not connected yet. Open the Google Sync tab and paste your Secret iCal URL.')
            return
        self._last_auto_sync_mono = time.monotonic()
        self.gcal_sync_btn.set_sensitive(False)
        self.gcal_sync_status_row.set_subtitle('Synchronizing with Google Calendar…')

        def worker():
            try:
                res = self.gcal.sync_now()
                GLib.idle_add(self._on_gcal_sync_done, True, res, silent)
            except Exception as exc:
                GLib.idle_add(self._on_gcal_sync_done, False, str(exc), silent)

        threading.Thread(target=worker, daemon=True).start()

    def _on_gcal_sync_done(self, ok, payload, silent=False):
        self.gcal_sync_btn.set_sensitive(self.gcal.is_connected())
        if ok:
            if not silent:
                self.toast(payload['status'])
            self._refresh_gcal_ui()
            self._refresh_calendar_ui()
        else:
            self.gcal_sync_status_row.set_subtitle(escape_markup(f'Sync error: {payload}'))
            if not silent:
                self.toast(f'Sync failed: {payload}')
        return False

    def _on_gcal_disconnect(self, *_):
        self.gcal.disconnect_account()
        self.toast('Disconnected Google Calendar account (local events preserved).')
        self._refresh_gcal_ui()
        self._refresh_calendar_ui()

    # -----------------------------------------------------------------------
    # Live timers
    # -----------------------------------------------------------------------
    def _tick_fast(self):
        if not self.win:
            return False
        if self.timer_running and not self._timer_editing:
            self.timer_entry.set_text(fmt_hms(self._current_timer_sec(), True))
        if self.cd_running and not self._cd_editing:
            rem = self._current_cd_sec()
            self.cd_entry.set_text(fmt_hms(rem))
            if rem <= 0.0:
                self.cd_running = False
                self.cd_remaining = 0.0
                self._update_cd_buttons()
                self._persist_clock_state()
                label = self.cd_label_row.get_text().strip() or 'Countdown Complete'
                self.toast(f'Countdown finished: {label}')
                # Mute background audio, play completion chime, notify, and restore background audio
                spawn_alarm_alert(['--mode', 'countdown', '--label', label])
        return True

    def _tick_ui(self):
        if not self.win:
            return False
        now = datetime.datetime.now().astimezone()
        use24 = bool(self.settings.get_boolean('clock-use-24h')) if self.settings else False
        t_str = now.strftime('%H:%M:%S') if use24 else now.strftime('%I:%M:%S %p').lstrip('0')
        self.clock_time_lbl.set_label(t_str)
        self.clock_date_lbl.set_label(now.strftime('%A, %B %-d, %Y'))
        self.clock_tz_lbl.set_label(f'System Time Zone: {now.tzname()} (UTC{now.strftime("%z")})')
        self._update_world_times()
        self._check_alarms_due(now)
        return True


def main():
    tab = 'clock'
    for i, a in enumerate(sys.argv[1:], 1):
        if a == '--tab' and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
        elif a.startswith('--tab='):
            tab = a.split('=', 1)[1].strip().lower()
    return ClockCalendarApp(tab).run(sys.argv)


if __name__ == '__main__':
    sys.exit(main())
