#!/usr/bin/python3
"""Local SQLite calendar store + secure Google Calendar OAuth 2.0 (PKCE) sync engine.

Security invariants:
  - ZERO Google passwords, OAuth client secrets, or tokens in source code.
  - User supplies their own Google Desktop OAuth client_id (and optional client_secret
    from Google Cloud Console `client_secret_*.json`).
  - OAuth tokens & client credentials are stored in GNOME Keyring via libsecret
    (`gi.repository.Secret`), falling back to a strict 0600 local file ONLY if
    Secret Service is unavailable (e.g. headless CI/container test).
"""

import base64
import datetime
import glob
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

DATA_DIR = os.path.join(
    os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')),
    'j-os',
)
CALENDAR_DB_PATH = os.path.join(DATA_DIR, 'calendar.db')
FALLBACK_SECRET_PATH = os.path.join(DATA_DIR, '.gcal-secrets.json')

GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GOOGLE_REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
GOOGLE_USERINFO_URL = 'https://www.googleapis.com/oauth2/v2/userinfo'
GOOGLE_CAL_API = 'https://www.googleapis.com/calendar/v3'
GOOGLE_SCOPES = 'https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/userinfo.email'

SECRET_SCHEMA_NAME = 'org.jos.GoogleCalendar'


# ---------------------------------------------------------------------------
# Secure secret storage (GNOME Keyring via libsecret + 0600 fallback)
# ---------------------------------------------------------------------------

def _secret_schema():
    import gi
    gi.require_version('Secret', '1')
    from gi.repository import Secret
    return Secret.Schema.new(
        SECRET_SCHEMA_NAME,
        Secret.SchemaFlags.NONE,
        {'account': Secret.SchemaAttributeType.STRING},
    )


def save_secret_bundle(bundle: dict) -> str:
    """Persist OAuth client/token JSON in GNOME Keyring (or 0600 file if keyring unavailable)."""
    payload = json.dumps(bundle)
    try:
        import gi
        gi.require_version('Secret', '1')
        from gi.repository import Secret
        ok = Secret.password_store_sync(
            _secret_schema(),
            {'account': 'default'},
            Secret.COLLECTION_DEFAULT,
            'J_OS Google Calendar OAuth Credentials',
            payload,
            None,
        )
        if ok:
            if os.path.exists(FALLBACK_SECRET_PATH):
                try:
                    os.remove(FALLBACK_SECRET_PATH)
                except OSError:
                    pass
            return 'gnome-keyring'
    except Exception:
        pass

    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    tmp = FALLBACK_SECRET_PATH + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(payload)
    os.chmod(tmp, 0o600)
    os.replace(tmp, FALLBACK_SECRET_PATH)
    return 'local-0600'


def load_secret_bundle() -> dict:
    try:
        import gi
        gi.require_version('Secret', '1')
        from gi.repository import Secret
        raw = Secret.password_lookup_sync(_secret_schema(), {'account': 'default'}, None)
        if raw:
            return json.loads(raw)
    except Exception:
        pass

    if os.path.isfile(FALLBACK_SECRET_PATH):
        try:
            with open(FALLBACK_SECRET_PATH, 'r', encoding='utf-8') as fh:
                return json.load(fh)
        except Exception:
            pass
    return {}


def clear_secret_bundle() -> None:
    try:
        import gi
        gi.require_version('Secret', '1')
        from gi.repository import Secret
        Secret.password_clear_sync(_secret_schema(), {'account': 'default'}, None)
    except Exception:
        pass
    if os.path.exists(FALLBACK_SECRET_PATH):
        try:
            os.remove(FALLBACK_SECRET_PATH)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Local SQLite Calendar Store (~/.local/share/j-os/calendar.db)
# ---------------------------------------------------------------------------

class CalendarStore:
    def __init__(self, db_path=CALENDAR_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calendars (
                    calendar_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'local',
                    summary TEXT NOT NULL,
                    access_role TEXT NOT NULL DEFAULT 'owner',
                    color TEXT DEFAULT '#55e6ff',
                    selected INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT NOT NULL UNIQUE,
                    calendar_id TEXT NOT NULL DEFAULT 'local',
                    source TEXT NOT NULL DEFAULT 'local',
                    google_event_id TEXT DEFAULT '',
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    location TEXT DEFAULT '',
                    start_iso TEXT NOT NULL,
                    end_iso TEXT NOT NULL,
                    all_day INTEGER NOT NULL DEFAULT 0,
                    reminder_minutes INTEGER NOT NULL DEFAULT 0,
                    etag TEXT DEFAULT '',
                    updated_at TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_iso);
                CREATE INDEX IF NOT EXISTS idx_events_cal ON events(calendar_id);
            """)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            conn.execute(
                """INSERT OR IGNORE INTO calendars (calendar_id, source, summary, access_role, color, selected, updated_at)
                   VALUES ('local', 'local', 'Local J_OS Calendar', 'owner', '#55e6ff', 1, ?)""",
                (now,),
            )

    def list_calendars(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM calendars ORDER BY CASE WHEN source='local' THEN 0 ELSE 1 END, summary"
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_calendar(self, calendar_id, summary, source='google', access_role='reader', color='#55e6ff', selected=None):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                'SELECT selected FROM calendars WHERE calendar_id = ?', (calendar_id,)
            ).fetchone()
            sel = int(selected) if selected is not None else (int(existing['selected']) if existing else 1)
            conn.execute(
                """INSERT INTO calendars (calendar_id, source, summary, access_role, color, selected, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(calendar_id) DO UPDATE SET
                     summary=excluded.summary, access_role=excluded.access_role,
                     color=excluded.color, selected=excluded.selected, updated_at=excluded.updated_at""",
                (calendar_id, source, summary, access_role, color, sel, now),
            )

    def set_calendar_selected(self, calendar_id, selected: bool):
        with self._connect() as conn:
            conn.execute(
                'UPDATE calendars SET selected = ? WHERE calendar_id = ?',
                (1 if selected else 0, calendar_id),
            )

    def get_calendar(self, calendar_id):
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM calendars WHERE calendar_id = ?', (calendar_id,)).fetchone()
            return dict(row) if row else None

    def list_events(self, start_iso=None, end_iso=None, include_unselected=False):
        q = """
            SELECT e.*, c.summary AS calendar_name, c.access_role AS calendar_role
            FROM events e
            LEFT JOIN calendars c ON e.calendar_id = c.calendar_id
            WHERE e.deleted = 0
        """
        params = []
        if not include_unselected:
            q += " AND (c.selected IS NULL OR c.selected = 1)"
        if start_iso:
            q += " AND e.end_iso >= ?"
            params.append(start_iso)
        if end_iso:
            q += " AND e.start_iso <= ?"
            params.append(end_iso)
        q += " ORDER BY e.start_iso ASC, e.title ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(q, params).fetchall()]

    def get_event(self, event_id):
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM events WHERE id = ?', (event_id,)).fetchone()
            return dict(row) if row else None

    def create_event(self, *, title, start_iso, end_iso, all_day=False, description='',
                     location='', reminder_minutes=0, calendar_id='local', source='local',
                     google_event_id='', etag='', uid=None):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        ev_uid = uid or f'jos-{uuid.uuid4().hex}'
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO events
                   (uid, calendar_id, source, google_event_id, title, description, location,
                    start_iso, end_iso, all_day, reminder_minutes, etag, updated_at, deleted)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (ev_uid, calendar_id, source, google_event_id, title.strip(),
                 description.strip(), location.strip(), start_iso, end_iso,
                 1 if all_day else 0, int(reminder_minutes or 0), etag or '', now),
            )
            return cur.lastrowid

    def update_event(self, event_id, *, title, start_iso, end_iso, all_day=False,
                     description='', location='', reminder_minutes=0, etag=None, google_event_id=None):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._connect() as conn:
            fields = [
                'title = ?', 'start_iso = ?', 'end_iso = ?', 'all_day = ?',
                'description = ?', 'location = ?', 'reminder_minutes = ?', 'updated_at = ?'
            ]
            vals = [title.strip(), start_iso, end_iso, 1 if all_day else 0,
                    description.strip(), location.strip(), int(reminder_minutes or 0), now]
            if etag is not None:
                fields.append('etag = ?')
                vals.append(etag)
            if google_event_id is not None:
                fields.append('google_event_id = ?')
                vals.append(google_event_id)
            vals.append(event_id)
            conn.execute(f"UPDATE events SET {', '.join(fields)} WHERE id = ?", vals)

    def delete_event(self, event_id):
        with self._connect() as conn:
            conn.execute('DELETE FROM events WHERE id = ?', (event_id,))

    def upsert_google_event(self, calendar_id, gev):
        gid = gev.get('id')
        if not gid:
            return
        if gev.get('status') == 'cancelled':
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM events WHERE source = 'google' AND calendar_id = ? AND google_event_id = ?",
                    (calendar_id, gid),
                )
            return
        start_obj = gev.get('start') or {}
        end_obj = gev.get('end') or {}
        if 'date' in start_obj and 'dateTime' not in start_obj:
            all_day = 1
            s_date_str = str(start_obj['date'])[:10]
            e_date_str = str(end_obj.get('date') or s_date_str)[:10]
            try:
                s_d = datetime.date.fromisoformat(s_date_str)
                e_d = datetime.date.fromisoformat(e_date_str)
                # Google Calendar API v3 all-day end.date is exclusive
                if e_d > s_d:
                    e_d = e_d - datetime.timedelta(days=1)
                e_date_str = e_d.isoformat()
            except ValueError:
                pass
            start_iso = s_date_str + 'T00:00:00'
            end_iso = e_date_str + 'T23:59:59'
        else:
            all_day = 0
            start_iso = str(start_obj.get('dateTime') or '')
            end_iso = str(end_obj.get('dateTime') or start_iso)
        if not start_iso:
            return

        rem_min = 0
        rem = gev.get('reminders') or {}
        overrides = rem.get('overrides') or []
        if overrides and isinstance(overrides[0], dict):
            rem_min = int(overrides[0].get('minutes') or 0)

        uid = f'gcal:{calendar_id}:{gid}'
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO events
                   (uid, calendar_id, source, google_event_id, title, description, location,
                    start_iso, end_iso, all_day, reminder_minutes, etag, updated_at, deleted)
                   VALUES (?, ?, 'google', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                   ON CONFLICT(uid) DO UPDATE SET
                     title=excluded.title, description=excluded.description,
                     location=excluded.location, start_iso=excluded.start_iso,
                     end_iso=excluded.end_iso, all_day=excluded.all_day,
                     reminder_minutes=excluded.reminder_minutes, etag=excluded.etag,
                     updated_at=excluded.updated_at, deleted=0""",
                (
                    uid, calendar_id, gid,
                    str(gev.get('summary') or '(No title)'),
                    str(gev.get('description') or ''),
                    str(gev.get('location') or ''),
                    start_iso, end_iso, all_day, rem_min,
                    str(gev.get('etag') or ''), now,
                ),
            )

    def replace_ical_events(self, calendar_id, events):
        """Replace all events for a google-ical calendar atomically so remote edits/deletes stay in sync."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM events WHERE source = 'google-ical' AND calendar_id = ?",
                (calendar_id,),
            )
            for ev in events:
                uid = f"ical:{calendar_id}:{ev['uid']}"
                conn.execute(
                    """INSERT OR REPLACE INTO events
                       (uid, calendar_id, source, google_event_id, title, description, location,
                        start_iso, end_iso, all_day, reminder_minutes, etag, updated_at, deleted)
                       VALUES (?, ?, 'google-ical', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0)""",
                    (
                        uid,
                        calendar_id,
                        ev['uid'],
                        ev['title'],
                        ev.get('description', ''),
                        ev.get('location', ''),
                        ev['start_iso'],
                        ev['end_iso'],
                        1 if ev.get('all_day') else 0,
                        int(ev.get('reminder_minutes') or 0),
                        now,
                    ),
                )

    def remove_calendar(self, calendar_id):
        if calendar_id == 'local':
            return
        with self._connect() as conn:
            conn.execute('DELETE FROM events WHERE calendar_id = ?', (calendar_id,))
            conn.execute('DELETE FROM calendars WHERE calendar_id = ?', (calendar_id,))

    def clear_google_data(self):
        with self._connect() as conn:
            conn.execute("DELETE FROM events WHERE source IN ('google', 'google-ical')")
            conn.execute("DELETE FROM calendars WHERE source IN ('google', 'google-ical')")


# ---------------------------------------------------------------------------
# RFC 5545 iCalendar (.ics) Parser for Google Calendar "Secret address in iCal format"
# ---------------------------------------------------------------------------

def _ics_unescape(text: str) -> str:
    return (
        str(text or '')
        .replace('\\n', '\n')
        .replace('\\N', '\n')
        .replace('\\,', ',')
        .replace('\\;', ';')
        .replace('\\\\', '\\')
    )


def _unfold_ics_lines(raw_text: str) -> list[str]:
    text = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    out = []
    for line in text.split('\n'):
        if line.startswith((' ', '\t')) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _parse_ics_prop(line: str):
    if ':' not in line:
        return None, {}, ''
    head, val = line.split(':', 1)
    parts = head.split(';')
    name = parts[0].strip().upper()
    params = {}
    for p in parts[1:]:
        if '=' in p:
            k, v = p.split('=', 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return name, params, val.strip()


def _parse_ics_dt(val: str, params: dict, cal_tz: str = ''):
    """Return (local_naive_dt, is_all_day) from an ICS DTSTART/DTEND value."""
    v = val.strip()
    is_date = params.get('VALUE', '').upper() == 'DATE' or (len(v) == 8 and v.isdigit())
    if is_date:
        d = datetime.datetime.strptime(v[:8], '%Y%m%d')
        return d, True

    local_tz = datetime.datetime.now().astimezone().tzinfo
    if v.endswith('Z'):
        dt = datetime.datetime.strptime(v[:15], '%Y%m%dT%H%M%S').replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(local_tz).replace(tzinfo=None), False

    dt = datetime.datetime.strptime(v[:15], '%Y%m%dT%H%M%S')
    tzid = params.get('TZID') or cal_tz
    if tzid:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tzid)).astimezone(local_tz).replace(tzinfo=None)
        except Exception:
            pass
    return dt, False


def _parse_valarm_minutes(trigger: str) -> int:
    m = re.match(r'^-?P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$', trigger.strip().upper())
    if not m:
        return 0
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    return days * 1440 + hours * 60 + mins


def _expand_rrule(start_dt: datetime.datetime, rrule_str: str, win_start: datetime.datetime, win_end: datetime.datetime):
    """Expand common RFC 5545 RRULEs (DAILY/WEEKLY/MONTHLY/YEARLY) within [win_start, win_end]."""
    kv = {}
    for part in rrule_str.split(';'):
        if '=' in part:
            k, v = part.split('=', 1)
            kv[k.strip().upper()] = v.strip().upper()
    freq = kv.get('FREQ', '')
    if freq not in ('DAILY', 'WEEKLY', 'MONTHLY', 'YEARLY'):
        return [start_dt]
    try:
        interval = max(1, int(kv.get('INTERVAL', '1')))
    except ValueError:
        interval = 1
    try:
        max_count = int(kv['COUNT']) if 'COUNT' in kv else None
    except ValueError:
        max_count = None
    until_dt = None
    if 'UNTIL' in kv:
        try:
            u_dt, _ = _parse_ics_dt(kv['UNTIL'], {})
            until_dt = u_dt
        except Exception:
            pass

    limit_end = min(win_end, until_dt) if until_dt else win_end
    if start_dt > limit_end:
        return []

    byday_map = {'MO': 0, 'TU': 1, 'WE': 2, 'TH': 3, 'FR': 4, 'SA': 5, 'SU': 6}
    bydays = []
    if 'BYDAY' in kv:
        for tok in kv['BYDAY'].split(','):
            code = tok[-2:]
            if code in byday_map:
                bydays.append(byday_map[code])

    out = []
    emitted = 0
    cur = start_dt

    # Fast-forward unbounded long-running RRULEs (e.g. daily events from years ago)
    # directly into the visible window so they never hit the loop safety cap prematurely.
    if max_count is None and cur < win_start:
        if freq == 'DAILY':
            step_days = max(1, interval)
            skip = max(0, ((win_start - cur).days // step_days) - 1)
            if skip > 0:
                cur = cur + datetime.timedelta(days=skip * step_days)
        elif freq == 'WEEKLY':
            step_days = 7 * max(1, interval)
            skip = max(0, ((win_start - cur).days // step_days) - 1)
            if skip > 0:
                cur = cur + datetime.timedelta(days=skip * step_days)
        elif freq == 'MONTHLY':
            months_diff = (win_start.year - cur.year) * 12 + (win_start.month - cur.month)
            skip = max(0, (months_diff // max(1, interval)) - 1)
            if skip > 0:
                m0 = (cur.year * 12 + (cur.month - 1)) + skip * max(1, interval)
                ny, nm = divmod(m0, 12)
                nm += 1
                for d_try in (start_dt.day, 30, 29, 28):
                    try:
                        cur = cur.replace(year=ny, month=nm, day=d_try)
                        break
                    except ValueError:
                        continue
        elif freq == 'YEARLY':
            years_diff = win_start.year - cur.year
            skip = max(0, (years_diff // max(1, interval)) - 1)
            if skip > 0:
                ny = cur.year + skip * max(1, interval)
                try:
                    cur = cur.replace(year=ny, month=start_dt.month, day=start_dt.day)
                except ValueError:
                    cur = cur.replace(year=ny, month=start_dt.month, day=28)

    safety = 0
    while cur <= limit_end and safety < 2500:
        safety += 1
        if freq == 'WEEKLY' and bydays:
            wk_mon = cur - datetime.timedelta(days=cur.weekday())
            for wd in sorted(set(bydays)):
                cand = wk_mon + datetime.timedelta(days=wd)
                cand = cand.replace(hour=start_dt.hour, minute=start_dt.minute, second=start_dt.second)
                if cand < start_dt or cand > limit_end:
                    continue
                emitted += 1
                if max_count is not None and emitted > max_count:
                    return out
                if cand >= win_start:
                    out.append(cand)
            cur = cur + datetime.timedelta(weeks=interval)
            continue

        emitted += 1
        if max_count is not None and emitted > max_count:
            break
        if cur >= win_start:
            out.append(cur)

        if freq == 'DAILY':
            cur = cur + datetime.timedelta(days=interval)
        elif freq == 'WEEKLY':
            cur = cur + datetime.timedelta(weeks=interval)
        elif freq == 'MONTHLY':
            m0 = (cur.year * 12 + (cur.month - 1)) + interval
            ny, nm = divmod(m0, 12)
            nm += 1
            # Clamp day to valid end-of-month
            for d_try in (start_dt.day, 30, 29, 28):
                try:
                    cur = cur.replace(year=ny, month=nm, day=d_try)
                    break
                except ValueError:
                    continue
        elif freq == 'YEARLY':
            ny = cur.year + interval
            try:
                cur = cur.replace(year=ny, month=start_dt.month, day=start_dt.day)
            except ValueError:
                cur = cur.replace(year=ny, month=start_dt.month, day=28)

    return out


def parse_ics_text(ics_text: str) -> tuple[str, list[dict]]:
    """Parse an RFC 5545 .ics string and return (calendar_name, normalized_events)."""
    cal_name = ''
    cal_tz = ''
    in_event = False
    in_alarm = False
    cur = {}
    raw_events = []

    for line in _unfold_ics_lines(ics_text):
        u = line.strip().upper()
        if u == 'BEGIN:VEVENT':
            in_event = True
            in_alarm = False
            cur = {'exdates': set(), 'reminder_minutes': 0}
            continue
        if u == 'END:VEVENT':
            if in_event and cur.get('dtstart'):
                raw_events.append(cur)
            in_event = False
            in_alarm = False
            cur = {}
            continue
        if u == 'BEGIN:VALARM':
            in_alarm = True
            continue
        if u == 'END:VALARM':
            in_alarm = False
            continue

        name, params, val = _parse_ics_prop(line)
        if not name:
            continue
        if not in_event:
            if name == 'X-WR-CALNAME' and val:
                cal_name = _ics_unescape(val)
            elif name == 'X-WR-TIMEZONE' and val:
                cal_tz = val
            continue

        if in_alarm:
            if name == 'TRIGGER' and val:
                mins = _parse_valarm_minutes(val)
                if mins > 0 and cur.get('reminder_minutes', 0) == 0:
                    cur['reminder_minutes'] = mins
            continue

        if name == 'UID':
            cur['uid'] = val
        elif name == 'SUMMARY':
            cur['title'] = _ics_unescape(val)
        elif name == 'DESCRIPTION':
            cur['description'] = _ics_unescape(val)
        elif name == 'LOCATION':
            cur['location'] = _ics_unescape(val)
        elif name == 'STATUS':
            cur['status'] = val.upper()
        elif name == 'DTSTART':
            cur['dtstart'] = (val, params)
        elif name == 'DTEND':
            cur['dtend'] = (val, params)
        elif name == 'RRULE':
            cur['rrule'] = val
        elif name == 'EXDATE':
            for tok in val.split(','):
                try:
                    ex_dt, _ = _parse_ics_dt(tok, params, cal_tz)
                    cur['exdates'].add(ex_dt.date().isoformat())
                except Exception:
                    pass

    now = datetime.datetime.now()
    win_start = now - datetime.timedelta(days=60)
    win_end = now + datetime.timedelta(days=365)

    events = []
    for idx, ev in enumerate(raw_events):
        if ev.get('status') == 'CANCELLED':
            continue
        try:
            s_dt, all_day = _parse_ics_dt(ev['dtstart'][0], ev['dtstart'][1], cal_tz)
        except Exception:
            continue
        duration = datetime.timedelta(hours=1)
        if ev.get('dtend'):
            try:
                e_dt, e_all = _parse_ics_dt(ev['dtend'][0], ev['dtend'][1], cal_tz)
                if all_day and e_all:
                    # RFC 5545 all-day DTEND is exclusive
                    days = max(1, (e_dt.date() - s_dt.date()).days)
                    duration = datetime.timedelta(days=days - 1, hours=23, minutes=59, seconds=59)
                else:
                    delta = e_dt - s_dt
                    duration = delta if delta.total_seconds() >= 0 else datetime.timedelta(hours=1)
            except Exception:
                pass
        elif all_day:
            duration = datetime.timedelta(hours=23, minutes=59, seconds=59)

        base_uid = ev.get('uid') or f'ev-{idx}-{s_dt.isoformat()}'
        title = (ev.get('title') or '(No title)').strip() or '(No title)'
        desc = ev.get('description', '')
        loc = ev.get('location', '')
        rem = int(ev.get('reminder_minutes') or 0)

        if ev.get('rrule'):
            occs = _expand_rrule(s_dt, ev['rrule'], win_start, win_end)
            for occ_i, occ_start in enumerate(occs):
                if occ_start.date().isoformat() in ev['exdates']:
                    continue
                occ_end = occ_start + duration
                events.append({
                    'uid': f'{base_uid}#r{occ_start.strftime("%Y%m%dT%H%M%S")}_{occ_i}',
                    'title': title,
                    'description': desc,
                    'location': loc,
                    'start_iso': occ_start.strftime('%Y-%m-%dT00:00:00') if all_day else occ_start.strftime('%Y-%m-%dT%H:%M:%S'),
                    'end_iso': occ_end.strftime('%Y-%m-%dT23:59:59') if all_day else occ_end.strftime('%Y-%m-%dT%H:%M:%S'),
                    'all_day': all_day,
                    'reminder_minutes': rem,
                })
        else:
            e_dt = s_dt + duration
            if e_dt < win_start or s_dt > win_end:
                continue
            events.append({
                'uid': base_uid,
                'title': title,
                'description': desc,
                'location': loc,
                'start_iso': s_dt.strftime('%Y-%m-%dT00:00:00') if all_day else s_dt.strftime('%Y-%m-%dT%H:%M:%S'),
                'end_iso': e_dt.strftime('%Y-%m-%dT23:59:59') if all_day else e_dt.strftime('%Y-%m-%dT%H:%M:%S'),
                'all_day': all_day,
                'reminder_minutes': rem,
            })

    return cal_name, events


def mask_ical_url(url: str) -> str:
    """Return a display-safe masked version of a Google Secret iCal URL."""
    s = str(url or '').strip()
    m = re.sub(r'(private-)[^/]+', r'\1••••••••', s)
    return m if len(m) <= 72 else m[:69] + '…'


def extract_email_from_ical_url(url: str) -> str:
    m = re.search(r'/ical/([^/]+)/', str(url or ''))
    if m:
        decoded = urllib.parse.unquote(m.group(1))
        if '@' in decoded:
            return decoded
    return ''


def fetch_ics_url(url: str, timeout: int = 15) -> str:
    clean = str(url or '').strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ('https', 'http') or not parsed.netloc:
        raise ValueError('Enter a valid https:// Google Calendar iCal (.ics) address.')
    req = urllib.request.Request(
        clean,
        headers={'User-Agent': 'J_OS-Calendar/2.1 (+https://local.invalid/j-os)'},
        method='GET',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(16 * 1024 * 1024)
            text = raw.decode('utf-8', errors='replace')
    except urllib.error.HTTPError as err:
        raise RuntimeError(f'Google iCal fetch failed (HTTP {err.code}). Verify the Secret iCal address is complete and has not been reset.') from err
    except Exception as err:
        raise RuntimeError(f'Could not fetch iCal feed: {err}') from err
    if 'BEGIN:VCALENDAR' not in text:
        raise RuntimeError('URL did not return a valid iCalendar (.ics) file. Copy the full "Secret address in iCal format" ending in basic.ics.')
    return text


# ---------------------------------------------------------------------------
# Google Calendar OAuth 2.0 (PKCE S256) + REST API v3 Client
# ---------------------------------------------------------------------------

def open_in_chrome(*urls):
    """Open one or more URLs specifically in Google Chrome (falls back to xdg-open)."""
    clean_urls = [str(u).strip() for u in urls if str(u or '').strip()]
    if not clean_urls:
        return False
    chrome_bin = None
    for cand in ('/usr/bin/google-chrome-stable', '/usr/bin/google-chrome', shutil.which('google-chrome-stable'), shutil.which('google-chrome')):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            chrome_bin = cand
            break
    if chrome_bin:
        subprocess.Popen([chrome_bin, *clean_urls], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    for u in clean_urls:
        subprocess.Popen(['xdg-open', u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return False


def find_downloaded_oauth_json(search_dirs=None, min_mtime=0.0):
    """Return the newest valid Google Desktop OAuth client_secret*.json path, or None."""
    dirs = search_dirs or [
        os.path.expanduser('~/Downloads'),
        DATA_DIR,
    ]
    candidates = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for pat in ('client_secret*.json', '*googleusercontent*.json', '*oauth*client*.json'):
            for path in glob.glob(os.path.join(d, pat)):
                if path.endswith('.crdownload') or path.endswith('.part') or not os.path.isfile(path):
                    continue
                try:
                    st = os.stat(path)
                    if st.st_size > 20 and st.st_mtime >= min_mtime:
                        candidates.append((st.st_mtime, path))
                except OSError:
                    continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in candidates:
        try:
            parse_google_client_json(path)
            return path
        except Exception:
            continue
    return None


def parse_google_client_json(path):
    """Extract client_id and optional client_secret from a Google Desktop OAuth JSON file."""
    with open(path, 'r', encoding='utf-8') as fh:
        doc = json.load(fh)
    section = doc.get('installed') or doc.get('web') or doc
    cid = str(section.get('client_id') or '').strip()
    csec = str(section.get('client_secret') or '').strip()
    if not cid:
        raise ValueError('JSON file does not contain a valid OAuth client_id.')
    return cid, csec


def _http_json(url, *, method='GET', headers=None, data=None, timeout=12):
    body = None
    hdrs = dict(headers or {})
    if isinstance(data, dict):
        body = json.dumps(data).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json; charset=utf-8')
    elif isinstance(data, bytes):
        body = data
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
            return resp.status, json.loads(raw.decode('utf-8')) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read(65536).decode('utf-8', errors='replace')
        try:
            detail = json.loads(raw).get('error', {})
            if isinstance(detail, dict):
                msg = detail.get('message') or raw
            else:
                msg = str(detail)
        except Exception:
            msg = raw or str(err)
        raise RuntimeError(f'Google API HTTP {err.code}: {msg}') from err


class GoogleCalendarClient:
    def __init__(self, store: CalendarStore, settings=None):
        self.store = store
        self.settings = settings

    def is_oauth_connected(self) -> bool:
        b = load_secret_bundle()
        return bool(b.get('client_id') and (b.get('refresh_token') or b.get('access_token')))

    def list_ical_feeds(self) -> list[dict]:
        b = load_secret_bundle()
        feeds = b.get('ical_feeds')
        return list(feeds) if isinstance(feeds, list) else []

    def is_connected(self) -> bool:
        return bool(self.list_ical_feeds()) or self.is_oauth_connected()

    def get_client_config(self):
        b = load_secret_bundle()
        email = b.get('email', '')
        if not email:
            for f in self.list_ical_feeds():
                if f.get('email'):
                    email = f['email']
                    break
        return b.get('client_id', ''), bool(b.get('client_secret')), email

    def add_ical_feed(self, url: str, name: str = '') -> dict:
        """Validate, fetch, store (in GNOME Keyring), and sync a Google Secret iCal (.ics) feed."""
        clean_url = str(url or '').strip()
        ics_text = fetch_ics_url(clean_url)
        detected_name, events = parse_ics_text(ics_text)
        email = extract_email_from_ical_url(clean_url)
        cal_name = name.strip() or detected_name or email or 'Google Calendar (iCal)'
        cal_id = 'ical-' + hashlib.sha256(clean_url.encode('utf-8')).hexdigest()[:16]

        bundle = load_secret_bundle()
        feeds = list(bundle.get('ical_feeds') or [])
        feeds = [f for f in feeds if f.get('calendar_id') != cal_id and f.get('url') != clean_url]
        feeds.append({
            'calendar_id': cal_id,
            'name': cal_name,
            'url': clean_url,
            'email': email,
            'masked_url': mask_ical_url(clean_url),
        })
        bundle['ical_feeds'] = feeds
        if email and not bundle.get('email'):
            bundle['email'] = email
        backend = save_secret_bundle(bundle)

        self.store.upsert_calendar(
            calendar_id=cal_id,
            summary=cal_name,
            source='google-ical',
            access_role='reader',
            color='#55e6ff',
            selected=True,
        )
        self.store.replace_ical_events(cal_id, events)

        stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        status = f'Synced {len(events)} event(s) from "{cal_name}" via Secret iCal ({backend}) at {stamp}'
        self._update_gsettings_status(
            email=email or cal_name,
            status=status,
            enabled=True,
        )
        return {
            'calendar_id': cal_id,
            'name': cal_name,
            'email': email,
            'events': len(events),
            'backend': backend,
            'status': status,
        }

    def remove_ical_feed(self, calendar_id: str):
        bundle = load_secret_bundle()
        feeds = [f for f in (bundle.get('ical_feeds') or []) if f.get('calendar_id') != calendar_id]
        bundle['ical_feeds'] = feeds
        if not feeds and not self.is_oauth_connected() and not bundle.get('client_id'):
            clear_secret_bundle()
            self._update_gsettings_status(email='', status='Disconnected', enabled=False)
        else:
            save_secret_bundle(bundle)
            if not feeds and not self.is_oauth_connected():
                self._update_gsettings_status(email='', status='Disconnected', enabled=False)
        self.store.remove_calendar(calendar_id)

    def save_client_config(self, client_id: str, client_secret: str = ''):
        b = load_secret_bundle()
        b['client_id'] = client_id.strip()
        if client_secret.strip():
            b['client_secret'] = client_secret.strip()
        return save_secret_bundle(b)

    def _update_gsettings_status(self, *, email=None, status=None, enabled=None):
        if self.settings is None:
            return
        try:
            if email is not None:
                self.settings.set_string('gcal-account-email', email)
            if status is not None:
                self.settings.set_string('gcal-last-sync-status', status)
            if enabled is not None:
                self.settings.set_boolean('gcal-sync-enabled', bool(enabled))
        except Exception:
            pass

    def authorize_interactive(self, timeout_sec=180) -> dict:
        """Run OAuth 2.0 + PKCE (S256) browser authorization with loopback callback."""
        bundle = load_secret_bundle()
        client_id = str(bundle.get('client_id') or '').strip()
        client_secret = str(bundle.get('client_secret') or '').strip()
        if not client_id:
            raise RuntimeError('Configure your Google OAuth Client ID (or load client_secret.json) first.')

        code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode('ascii')
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode('ascii')).digest()
        ).rstrip(b'=').decode('ascii')
        state = secrets.token_urlsafe(24)

        result = {'code': None, 'error': None}
        done = threading.Event()

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != '/callback':
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                got_state = (qs.get('state') or [''])[0]
                if got_state != state:
                    result['error'] = 'OAuth state mismatch'
                elif 'error' in qs:
                    result['error'] = (qs.get('error') or ['access_denied'])[0]
                elif 'code' in qs:
                    result['code'] = qs['code'][0]
                else:
                    result['error'] = 'Missing authorization code'

                ok = result['code'] is not None
                msg = (
                    'Authorization successful! You can close this tab and return to J_OS Calendar.'
                    if ok else f"Authorization failed: {html.escape(str(result['error']))}"
                )
                body = f'<html><body style="background:#07131d;color:#e7fbff;font-family:sans-serif;padding:40px"><h2>J_OS Google Calendar</h2><p>{msg}</p></body></html>'.encode('utf-8')
                self.send_response(200 if ok else 400)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done.set()

        srv = http.server.HTTPServer(('127.0.0.1', 0), CallbackHandler)
        port = srv.server_port
        redirect_uri = f'http://127.0.0.1:{port}/callback'
        srv.timeout = 1.0

        def serve_until_done():
            deadline = time.monotonic() + timeout_sec
            while not done.is_set() and time.monotonic() < deadline:
                srv.handle_request()
            srv.server_close()

        t = threading.Thread(target=serve_until_done, daemon=True)
        t.start()

        auth_params = urllib.parse.urlencode({
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'response_type': 'code',
            'scope': GOOGLE_SCOPES,
            'access_type': 'offline',
            'prompt': 'consent',
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
        })
        auth_url = f'{GOOGLE_AUTH_URL}?{auth_params}'
        open_in_chrome(auth_url)

        if not done.wait(timeout_sec):
            raise RuntimeError('Google sign-in timed out before browser callback completed.')
        if result['error'] or not result['code']:
            raise RuntimeError(f"Google authorization failed: {result['error']}")

        token_form = {
            'client_id': client_id,
            'code': result['code'],
            'code_verifier': code_verifier,
            'grant_type': 'authorization_code',
            'redirect_uri': redirect_uri,
        }
        if client_secret:
            token_form['client_secret'] = client_secret

        _st, tok = _http_json(
            GOOGLE_TOKEN_URL,
            method='POST',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data=urllib.parse.urlencode(token_form).encode('utf-8'),
        )
        access_token = tok.get('access_token')
        if not access_token:
            raise RuntimeError('Google token response missing access_token.')

        bundle['access_token'] = access_token
        if tok.get('refresh_token'):
            bundle['refresh_token'] = tok['refresh_token']
        bundle['expires_at'] = time.time() + int(tok.get('expires_in') or 3500) - 60

        # Fetch account email for display
        email = ''
        try:
            _, ui = _http_json(GOOGLE_USERINFO_URL, headers={'Authorization': f'Bearer {access_token}'})
            email = str(ui.get('email') or '')
        except Exception:
            pass
        bundle['email'] = email
        backend = save_secret_bundle(bundle)
        self._update_gsettings_status(
            email=email or 'Authorized Google Account',
            status=f'Connected ({backend}) — ready to sync',
            enabled=True,
        )
        return {'email': email, 'backend': backend}

    def _get_valid_access_token(self) -> str:
        bundle = load_secret_bundle()
        access = bundle.get('access_token')
        expires = float(bundle.get('expires_at') or 0)
        if access and time.time() < expires:
            return access
        refresh = bundle.get('refresh_token')
        client_id = bundle.get('client_id')
        if not refresh or not client_id:
            raise RuntimeError('Google account is not authorized or refresh token expired. Please reconnect.')
        form = {
            'client_id': client_id,
            'refresh_token': refresh,
            'grant_type': 'refresh_token',
        }
        if bundle.get('client_secret'):
            form['client_secret'] = bundle['client_secret']
        _st, tok = _http_json(
            GOOGLE_TOKEN_URL,
            method='POST',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data=urllib.parse.urlencode(form).encode('utf-8'),
        )
        bundle['access_token'] = tok['access_token']
        bundle['expires_at'] = time.time() + int(tok.get('expires_in') or 3500) - 60
        save_secret_bundle(bundle)
        return bundle['access_token']

    def sync_now(self) -> dict:
        """Synchronize all connected Google Calendar Secret iCal feeds (and OAuth calendars if configured)."""
        pulled = 0
        synced_cals = 0
        total_cals = 0

        # 1. Sync Google Secret iCal (.ics) feeds
        feeds = self.list_ical_feeds()
        existing_cals = {c['calendar_id']: c for c in self.store.list_calendars()}
        for feed in feeds:
            total_cals += 1
            cid = feed['calendar_id']
            cal_row = existing_cals.get(cid)
            if cal_row is not None and not cal_row['selected']:
                continue
            ics_text = fetch_ics_url(feed['url'])
            detected_name, events = parse_ics_text(ics_text)
            summary = feed.get('name') or detected_name or feed.get('email') or 'Google Calendar (iCal)'
            self.store.upsert_calendar(
                calendar_id=cid,
                summary=summary,
                source='google-ical',
                access_role='reader',
                color='#55e6ff',
            )
            self.store.replace_ical_events(cid, events)
            pulled += len(events)
            synced_cals += 1

        # 2. Sync Google OAuth 2.0 calendars if authorized
        if self.is_oauth_connected():
            token = self._get_valid_access_token()
            hdrs = {'Authorization': f'Bearer {token}'}
            _, cal_resp = _http_json(f'{GOOGLE_CAL_API}/users/me/calendarList', headers=hdrs)
            g_cals = cal_resp.get('items') or []
            total_cals += len(g_cals)
            for c in g_cals:
                cid = c.get('id')
                if not cid:
                    continue
                self.store.upsert_calendar(
                    calendar_id=cid,
                    summary=str(c.get('summary') or cid),
                    source='google',
                    access_role=str(c.get('accessRole') or 'reader'),
                    color=str(c.get('backgroundColor') or '#55e6ff'),
                )

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            t_min = (now_utc - datetime.timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%SZ')
            t_max = (now_utc + datetime.timedelta(days=365)).strftime('%Y-%m-%dT%H:%M:%SZ')

            for cal in self.store.list_calendars():
                if cal['source'] != 'google' or not cal['selected']:
                    continue
                synced_cals += 1
                cid_enc = urllib.parse.quote(cal['calendar_id'], safe='')
                qs = urllib.parse.urlencode({
                    'singleEvents': 'true',
                    'orderBy': 'startTime',
                    'timeMin': t_min,
                    'timeMax': t_max,
                    'maxResults': '250',
                })
                _, ev_resp = _http_json(f'{GOOGLE_CAL_API}/calendars/{cid_enc}/events?{qs}', headers=hdrs)
                for gev in ev_resp.get('items') or []:
                    self.store.upsert_google_event(cal['calendar_id'], gev)
                    pulled += 1

        if total_cals == 0:
            raise RuntimeError('No Google Calendar Secret iCal URL or OAuth account is connected yet.')

        stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        status = f'Synced {pulled} event(s) across {synced_cals} calendar(s) at {stamp}'
        self._update_gsettings_status(status=status)
        return {'calendars': total_cals, 'synced_calendars': synced_cals, 'events': pulled, 'status': status}

    def push_create_event(self, calendar_id, *, title, start_iso, end_iso, all_day=False,
                          description='', location='', reminder_minutes=0):
        token = self._get_valid_access_token()
        body = self._build_google_payload(title, start_iso, end_iso, all_day, description, location, reminder_minutes)
        cid_enc = urllib.parse.quote(calendar_id, safe='')
        _, created = _http_json(
            f'{GOOGLE_CAL_API}/calendars/{cid_enc}/events',
            method='POST',
            headers={'Authorization': f'Bearer {token}'},
            data=body,
        )
        return created

    def push_update_event(self, calendar_id, google_event_id, *, title, start_iso, end_iso,
                          all_day=False, description='', location='', reminder_minutes=0):
        token = self._get_valid_access_token()
        body = self._build_google_payload(title, start_iso, end_iso, all_day, description, location, reminder_minutes)
        cid_enc = urllib.parse.quote(calendar_id, safe='')
        eid_enc = urllib.parse.quote(google_event_id, safe='')
        _, updated = _http_json(
            f'{GOOGLE_CAL_API}/calendars/{cid_enc}/events/{eid_enc}',
            method='PATCH',
            headers={'Authorization': f'Bearer {token}'},
            data=body,
        )
        return updated

    def push_delete_event(self, calendar_id, google_event_id):
        token = self._get_valid_access_token()
        cid_enc = urllib.parse.quote(calendar_id, safe='')
        eid_enc = urllib.parse.quote(google_event_id, safe='')
        _http_json(
            f'{GOOGLE_CAL_API}/calendars/{cid_enc}/events/{eid_enc}',
            method='DELETE',
            headers={'Authorization': f'Bearer {token}'},
        )

    @staticmethod
    def _build_google_payload(title, start_iso, end_iso, all_day, description, location, reminder_minutes):
        if all_day:
            s_date = start_iso[:10]
            e_dt = datetime.date.fromisoformat(end_iso[:10]) + datetime.timedelta(days=1)
            start_obj = {'date': s_date}
            end_obj = {'date': e_dt.isoformat()}
        else:
            local_tz = datetime.datetime.now().astimezone().tzinfo
            s_dt = datetime.datetime.fromisoformat(start_iso)
            e_dt = datetime.datetime.fromisoformat(end_iso)
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=local_tz)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=local_tz)
            start_obj = {'dateTime': s_dt.isoformat()}
            end_obj = {'dateTime': e_dt.isoformat()}
        payload = {
            'summary': title,
            'description': description,
            'location': location,
            'start': start_obj,
            'end': end_obj,
        }
        if reminder_minutes and int(reminder_minutes) > 0:
            payload['reminders'] = {
                'useDefault': False,
                'overrides': [{'method': 'popup', 'minutes': int(reminder_minutes)}],
            }
        return payload

    def disconnect_account(self):
        bundle = load_secret_bundle()
        tok = bundle.get('refresh_token') or bundle.get('access_token')
        if tok:
            try:
                _http_json(
                    GOOGLE_REVOKE_URL,
                    method='POST',
                    headers={'Content-Type': 'application/x-www-form-urlencoded'},
                    data=urllib.parse.urlencode({'token': tok}).encode('utf-8'),
                    timeout=5,
                )
            except Exception:
                pass
        clear_secret_bundle()
        self.store.clear_google_data()
        self._update_gsettings_status(email='', status='Disconnected', enabled=False)
