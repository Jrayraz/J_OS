#!/usr/bin/python3
"""J_OS PULSE Desktop Local News Webapp Server.

Runs a lightweight stdlib HTTP server on 127.0.0.1:17420 serving four dedicated
J_OS-themed news webapps:
  - /country : Workspace 1 — Country headlines (e.g. United States)
  - /state   : Workspace 2 — State news (e.g. Missouri)
  - /local   : Workspace 3 — Local news (e.g. Willow Springs, Missouri)
  - /topics  : Workspace 4 — 5 interactive tabs (1 per user-chosen topic)

Uses only Python 3 stdlib (zero pip dependencies) and caches RSS feeds for 5 minutes
to keep CPU and RAM usage tiny.
"""

import argparse
import concurrent.futures
import datetime
import email.utils
import html
import http.server
import json
import os
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HOST = '127.0.0.1'
DEFAULT_PORT = 17420
CACHE_TTL_SEC = 300
EXT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(
    os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')),
    'j-os',
)
PULSE_CONFIG_PATH = os.path.join(DATA_DIR, 'pulse-config.json')
USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36'
)

DEFAULT_THEME = {
    'theme-vitals-bg': 'rgba(3, 10, 16, 0.96)',
    'theme-widget-bg': 'rgba(5, 15, 23, 0.90)',
    'theme-webapp-color': '#55e6ff',
    'theme-text-color': '#e7fbff',
    'theme-accent-color': '#55e6ff',
}

_FEED_CACHE = {}  # key -> (ts_monotonic, items_dict)
_FEED_CACHE_MAX = 64
_CACHE_LOCK = threading.Lock()
_COUNTY_LOCK = threading.Lock()
_GS_LOCK = threading.Lock()
_GS_SETTINGS = None
_GS_INIT_DONE = False
try:
    _SCRIPT_MTIME = int(os.path.getmtime(os.path.abspath(__file__)))
except OSError:
    _SCRIPT_MTIME = 0


def _parse_desktop_exec(raw_exec):
    """Parse a .desktop Exec= line into an argv prefix with field codes stripped."""
    try:
        tokens = shlex.split(raw_exec)
    except ValueError:
        tokens = raw_exec.split()
    cleaned = []
    for tok in tokens:
        if tok in ('%u', '%U', '%f', '%F', '%i', '%c', '%k', '%d', '%D', '%n', '%N', '%v', '%m'):
            continue
        tok = re.sub(r'%[uUfFickdDnNvm]', '', tok)
        if tok:
            cleaned.append(tok)
    if not cleaned:
        return None, None
    exe_tok = cleaned[0]
    exe_path = exe_tok if os.path.isabs(exe_tok) else (shutil.which(exe_tok) or '')
    if not exe_path or not os.path.isfile(exe_path) or not os.access(exe_path, os.X_OK):
        return None, None
    cleaned[0] = exe_path
    return exe_path, cleaned


def discover_system_browsers():
    """Dynamically discover all real web browsers installed on the system.

    Scans standard .desktop entries (including Snap & Flatpak exports) with
    `WebBrowser` category (excluding J_OS webapp tiles) plus well-known browser
    executables, deduplicated by resolved argv/realpath.
    """
    known_bins = [
        ('google-chrome', 'Google Chrome', ['/usr/bin/google-chrome-stable', '/usr/bin/google-chrome']),
        ('microsoft-edge', 'Microsoft Edge', ['/usr/bin/microsoft-edge-stable', '/usr/bin/microsoft-edge']),
        ('firefox', 'Firefox', ['/usr/bin/firefox', '/usr/bin/firefox-esr', '/snap/bin/firefox']),
        ('google-chrome-beta', 'Google Chrome Beta', ['/usr/bin/google-chrome-beta']),
        ('chromium', 'Chromium', ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/snap/bin/chromium']),
        ('brave', 'Brave Browser', ['/usr/bin/brave-browser', '/usr/bin/brave-browser-stable']),
        ('vivaldi', 'Vivaldi', ['/usr/bin/vivaldi-stable', '/usr/bin/vivaldi']),
        ('opera', 'Opera', ['/usr/bin/opera']),
        ('epiphany', 'GNOME Web', ['/usr/bin/epiphany', '/usr/bin/epiphany-browser']),
    ]

    found = []
    seen_keys = set()
    seen_ids = set()

    def _add(bid, name, exe_path, argv=None):
        if not exe_path or not os.path.isfile(exe_path) or not os.access(exe_path, os.X_OK):
            return
        real = os.path.realpath(exe_path)
        cmd_argv = list(argv) if argv else [exe_path]
        dedup_key = (real, tuple(cmd_argv[1:]))
        if dedup_key in seen_keys or bid in seen_ids:
            return
        seen_keys.add(dedup_key)
        seen_ids.add(bid)
        found.append({'id': bid, 'name': name, 'exec': exe_path, 'argv': cmd_argv})

    # 1. Preferred well-known browsers first (clean order & labels)
    for bid, name, paths in known_bins:
        for p in paths:
            if os.path.isfile(p) and os.access(p, os.X_OK):
                _add(bid, name, p)
                break
        else:
            w = shutil.which(bid)
            if w:
                _add(bid, name, w)

    # 2. Scan standard, Snap, and Flatpak application directories for WebBrowser .desktop files
    app_dirs = [
        '/usr/share/applications',
        '/var/lib/snapd/desktop/applications',
        '/var/lib/flatpak/exports/share/applications',
        os.path.expanduser('~/.local/share/flatpak/exports/share/applications'),
        os.path.expanduser('~/.local/share/applications'),
    ]
    for d in app_dirs:
        if not os.path.isdir(d):
            continue
        try:
            entries = sorted(os.listdir(d))
        except OSError:
            continue
        for fname in entries:
            if not fname.endswith('.desktop'):
                continue
            low = fname.lower()
            if low.startswith(('jos-webapp-', 'jos-pulse-', 'j-os-')):
                continue
            fpath = os.path.join(d, fname)
            try:
                with open(fpath, 'r', encoding='utf-8', errors='replace') as fh:
                    text = fh.read(16384)
            except OSError:
                continue
            # Only read the primary [Desktop Entry] section
            sec = text.split('\n[', 1)[0]
            if 'WebBrowser' not in sec:
                continue
            if re.search(r'^NoDisplay\s*=\s*true\b', sec, re.MULTILINE | re.IGNORECASE):
                continue
            m_name = re.search(r'^Name\s*=\s*(.+)$', sec, re.MULTILINE)
            m_exec = re.search(r'^Exec\s*=\s*(.+)$', sec, re.MULTILINE)
            if not m_name or not m_exec:
                continue
            exe_path, cmd_argv = _parse_desktop_exec(m_exec.group(1).strip())
            if not exe_path or not cmd_argv:
                continue
            bid = re.sub(r'[^a-z0-9._-]+', '-', fname[:-8].lower())
            _add(bid, m_name.group(1).strip(), exe_path, cmd_argv)

    return found


def _get_gsettings_locked():
    """Lazily load and cache Gio.Settings once (caller must hold _GS_LOCK)."""
    global _GS_SETTINGS, _GS_INIT_DONE
    if _GS_INIT_DONE:
        return _GS_SETTINGS
    _GS_INIT_DONE = True
    try:
        import gi
        gi.require_version('Gio', '2.0')
        from gi.repository import Gio
        schema_dir = os.path.join(EXT_DIR, 'schemas')
        src = Gio.SettingsSchemaSource.new_from_directory(
            schema_dir, Gio.SettingsSchemaSource.get_default(), False)
        schema = src.lookup('org.gnome.shell.extensions.jonathan-desktop', True)
        if not schema:
            default_src = Gio.SettingsSchemaSource.get_default()
            schema = default_src.lookup('org.gnome.shell.extensions.jonathan-desktop', True) if default_src else None
        if schema:
            _GS_SETTINGS = Gio.Settings.new_full(schema, None, None)
    except Exception:
        _GS_SETTINGS = None
    return _GS_SETTINGS


def read_config():
    cfg = {
        'configured': False,
        'zip': '',
        'city': '',
        'state': '',
        'country': 'United States',
        'country_code': 'US',
        'topics': [],
        'theme': dict(DEFAULT_THEME),
    }
    if os.path.isfile(PULSE_CONFIG_PATH):
        try:
            with open(PULSE_CONFIG_PATH, 'r', encoding='utf-8') as fh:
                doc = json.load(fh)
            for k in ('configured', 'zip', 'city', 'state', 'country', 'country_code'):
                if k in doc:
                    cfg[k] = doc[k]
            if isinstance(doc.get('topics'), list):
                cfg['topics'] = [str(t).strip() for t in doc['topics'][:5]]
            if isinstance(doc.get('local_feeds'), list):
                cfg['local_feeds'] = doc['local_feeds']
            if isinstance(doc.get('theme'), dict):
                cfg['theme'].update({k: v for k, v in doc['theme'].items() if v})
        except Exception:
            pass

    # Overlay live GSettings authoritatively under lock (honors Snapshot Load / Reset / gsettings set)
    with _GS_LOCK:
        gs = _get_gsettings_locked()
        if gs is not None:
            try:
                for k in DEFAULT_THEME:
                    val = gs.get_string(k)
                    if val:
                        cfg['theme'][k] = val
                if gs.get_boolean('pulse-configured'):
                    cfg['configured'] = True
                    cfg['zip'] = gs.get_string('pulse-zip').strip()
                    cfg['city'] = gs.get_string('pulse-city').strip()
                    cfg['state'] = gs.get_string('pulse-state').strip()
                    cfg['country'] = gs.get_string('pulse-country').strip() or 'United States'
                    cfg['country_code'] = gs.get_string('pulse-country-code').strip() or 'US'
                    try:
                        t = json.loads(gs.get_string('pulse-topics') or '[]')
                        if isinstance(t, list):
                            cfg['topics'] = [str(x).strip() for x in t[:5]]
                    except Exception:
                        pass
            except Exception:
                pass

    while len(cfg['topics']) < 5:
        cfg['topics'].append('')
    return cfg


def strip_html(raw):
    text = re.sub(r'<[^>]+>', ' ', str(raw or ''))
    text = html.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


def parse_pub_timestamp(pub_date_str):
    if not pub_date_str:
        return 0.0
    try:
        dt = email.utils.parsedate_to_datetime(pub_date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def format_relative_time(pub_date_str):
    if not pub_date_str:
        return ''
    try:
        dt = email.utils.parsedate_to_datetime(pub_date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        diff = max(0, int((now - dt.astimezone(datetime.timezone.utc)).total_seconds()))
        if diff < 60:
            return 'just now'
        if diff < 3600:
            return f'{diff // 60}m ago'
        if diff < 86400:
            return f'{diff // 3600}h ago'
        return f'{diff // 86400}d ago'
    except Exception:
        return pub_date_str[:16]


def unwrap_direct_article_url(link):
    """Extract the real direct publisher URL from Bing News RSS click links."""
    s = str(link or '').strip()
    try:
        u = urllib.parse.urlsplit(s)
        host = (u.netloc or '').lower()
        if 'bing.com' in host and '/news/apiclick' in (u.path or '').lower():
            qs = urllib.parse.parse_qs(u.query)
            target = (qs.get('url') or [''])[0].strip()
            if target.startswith(('http://', 'https://')):
                return target
    except Exception:
        pass
    return s


def _source_from_url(url):
    try:
        host = (urllib.parse.urlsplit(url).netloc or '').lower()
        host = re.sub(r'^(?:www\.|feeds\.|rss\.)', '', host)
        return host or 'News'
    except Exception:
        return 'News'


def _parse_xml_resilient(xml_bytes):
    """Parse RSS/Atom XML cleanly, rejecting HTML error pages and recovering truncated feeds."""
    if not xml_bytes:
        raise ValueError('Empty feed response')
    raw = xml_bytes.lstrip(b'\xef\xbb\xbf \t\r\n')
    head = raw[:512].lower()
    if head.startswith((b'<!doctype html', b'<html', b'<script')) and b'<rss' not in head and b'<feed' not in head:
        raise ValueError('Upstream returned HTML page instead of RSS/Atom XML')
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        # Recover if an oversized RSS feed was truncated mid-item
        last_item = raw.rfind(b'</item>')
        if last_item > 0:
            recovered = raw[:last_item + len(b'</item>')] + b'</channel></rss>'
            return ET.fromstring(recovered)
        last_entry = raw.rfind(b'</entry>')
        if last_entry > 0:
            recovered = raw[:last_entry + len(b'</entry>')] + b'</feed>'
            return ET.fromstring(recovered)
        raise


def _parse_iso_or_rfc_ts(pub_date_str):
    ts = parse_pub_timestamp(pub_date_str)
    if ts > 0:
        return ts
    try:
        dt = datetime.datetime.fromisoformat(str(pub_date_str).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def parse_rss_items(xml_bytes, limit=28, default_source=''):
    items = []
    root = _parse_xml_resilient(xml_bytes)
    chan_title = ''
    ch = root.find('.//channel/title')
    if ch is None:
        for child in root:
            if child.tag.endswith('}title') or child.tag == 'title':
                ch = child
                break
    if ch is not None and ch.text:
        chan_title = html.unescape(ch.text.strip())

    # Support both RSS <item> and Atom <entry>
    nodes = root.findall('.//item')
    is_atom = False
    if not nodes:
        nodes = [el for el in root.iter() if el.tag.endswith('}entry') or el.tag == 'entry']
        is_atom = bool(nodes)

    for node in nodes:
        if is_atom:
            raw_title = ''
            raw_link = ''
            pub_date = ''
            desc_raw = ''
            source = ''
            for child in node:
                tag = child.tag.rsplit('}', 1)[-1]
                if tag == 'title' and child.text:
                    raw_title = child.text.strip()
                elif tag == 'link':
                    href = child.attrib.get('href') or (child.text or '').strip()
                    rel = child.attrib.get('rel', 'alternate')
                    if href and (not raw_link or rel == 'alternate'):
                        raw_link = href.strip()
                elif tag in ('published', 'updated') and child.text and not pub_date:
                    pub_date = child.text.strip()
                elif tag in ('summary', 'content') and child.text and not desc_raw:
                    desc_raw = child.text
        else:
            raw_title = (node.findtext('title') or '').strip()
            raw_link = (node.findtext('link') or '').strip()
            pub_date = (node.findtext('pubDate') or '').strip()
            desc_raw = node.findtext('description') or ''
            source = ''
            source_el = node.find('source')
            if source_el is not None and source_el.text:
                source = source_el.text.strip()
            if not source:
                for child in node:
                    if child.tag.endswith('}Source') or child.tag == 'Source':
                        if child.text and child.text.strip():
                            source = child.text.strip()
                            break

        raw_title = html.unescape(raw_title)
        link = unwrap_direct_article_url(raw_link)
        desc = strip_html(desc_raw)
        title = raw_title

        # Only split "Headline - Publisher" on aggregator feeds where default_source is empty;
        # direct publisher feeds (e.g. West Plains Daily Quill, NPR) may legitimately contain " - ".
        if source:
            source = html.unescape(source)
            if title.endswith(f' - {source}'):
                title = title[:-len(source) - 3].strip()
        elif default_source:
            source = default_source
        elif ' - ' in title:
            parts = title.rsplit(' - ', 1)
            if 2 <= len(parts[1]) <= 48:
                title, source = parts[0].strip(), parts[1].strip()

        if not source:
            source = default_source or (chan_title if chan_title and 'bing' not in chan_title.lower() else _source_from_url(link))

        if desc and title and desc.lower().startswith(title.lower()[:32]):
            desc = ''
        if len(desc) > 220:
            desc = desc[:219].rstrip() + '…'

        if not title or not link:
            continue
        link_scheme = (urllib.parse.urlsplit(link).scheme or '').lower()
        if link_scheme not in ('http', 'https'):
            continue
        # Never emit Google News /rss/articles/ redirector URLs that trigger Google's "Sorry..." gate
        if 'news.google.com/rss/articles/' in link.lower():
            continue
        ts = _parse_iso_or_rfc_ts(pub_date)
        age = format_relative_time(pub_date)
        if not age and ts > 0:
            diff = max(0, int(time.time() - ts))
            age = 'just now' if diff < 60 else (f'{diff // 60}m ago' if diff < 3600 else (f'{diff // 3600}h ago' if diff < 86400 else f'{diff // 86400}d ago'))
        items.append({
            'title': title,
            'link': link,
            'source': source or 'News',
            'published': pub_date,
            'published_ts': ts,
            'age': age,
            'summary': desc,
        })
        if len(items) >= limit:
            break
    return items


DIRECT_TOPIC_FEEDS = [
    (('nasa', 'space', 'astronomy'), 'NASA', 'https://www.nasa.gov/rss/dyn/breaking_news.rss'),
    (('tech', 'technology', 'computing', 'software', 'ai'), 'Ars Technica', 'https://feeds.arstechnica.com/arstechnica/index'),
    (('science', 'physics', 'biology', 'research'), 'ScienceDaily', 'https://www.sciencedaily.com/rss/top/science.xml'),
    (('world', 'international', 'global'), 'BBC World', 'https://feeds.bbci.co.uk/news/world/rss.xml'),
    (('government', 'politics', 'policy', 'congress', 'white house'), 'NPR Politics', 'https://feeds.npr.org/1014/rss.xml'),
    (('business', 'finance', 'economy', 'markets'), 'NPR Business', 'https://feeds.npr.org/1006/rss.xml'),
    (('health', 'medicine'), 'NPR Health', 'https://feeds.npr.org/103537970/rss.xml'),
]

# Direct hometown / regional local news RSS feeds matched by ZIP prefix, county, or city+state
LOCAL_OUTLET_CATALOG = [
    {
        'state': 'missouri',
        'zip_prefixes': ('657', '656', '655', '658'),
        'counties': ('howell', 'texas', 'douglas', 'ozark', 'oregon', 'shannon', 'wright', 'greene', 'christian', 'webster'),
        'cities': ('willow springs', 'west plains', 'mountain view', 'cabool', 'houston', 'pomona', 'thayer', 'ava', 'gainesville', 'springfield'),
        'feeds': [
            ('West Plains Daily Quill', 'https://www.westplainsdailyquill.net/feed/'),
            ('Ozark Radio News', 'https://www.ozarkradionews.com/feed/'),
            ('Houston Herald', 'https://www.houstonherald.com/feed/'),
            ('OzarksFirst (KOLR10)', 'https://www.ozarksfirst.com/feed/'),
            ('KY3 News', 'https://www.ky3.com/arc/outboundfeeds/rss/?outputType=xml'),
        ],
    },
]

STATE_OUTLET_CATALOG = {
    'missouri': [
        ('Missouri Independent', 'https://missouriindependent.com/feed/'),
    ],
}

_COUNTY_CACHE = {}  # (zip, city, state) -> (ts_mono, county_name, ok)


def resolve_local_county(zip_code, city, state, country_code='US'):
    """Resolve US county name from ZIP/city/state (thread-safe, retries transient failures)."""
    key = (str(zip_code or '').strip(), str(city or '').strip().lower(), str(state or '').strip().lower())
    now = time.monotonic()
    with _COUNTY_LOCK:
        cached = _COUNTY_CACHE.get(key)
        if cached:
            ts, val, ok = cached
            if ok or (now - ts) < 120.0:
                return val
    if not key[0] and not key[1]:
        return ''
    county = ''
    ok = False
    try:
        params = {'format': 'json', 'addressdetails': '1', 'limit': '1'}
        if key[0]:
            params['postalcode'] = key[0]
            params['countrycodes'] = (country_code or 'us').lower()
        else:
            params['q'] = f'{city}, {state}'
        url = 'https://nominatim.openstreetmap.org/search?' + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={'User-Agent': 'J_OS-PULSE/2.2 (+https://local.invalid/j-os)'})
        with urllib.request.urlopen(req, timeout=4) as resp:
            rows = json.loads(resp.read(65536).decode('utf-8', errors='replace'))
        ok = True
        if rows and isinstance(rows, list):
            addr = rows[0].get('address') or {}
            county = str(addr.get('county') or '').strip()
    except Exception:
        ok = False
    with _COUNTY_LOCK:
        if len(_COUNTY_CACHE) >= 64:
            _COUNTY_CACHE.clear()
        _COUNTY_CACHE[key] = (now, county, ok)
    return county


def _match_local_outlets(zip_code, city, state, county):
    st_low = (state or '').strip().lower()
    city_low = (city or '').strip().lower()
    county_low = (county or '').strip().lower().replace(' county', '').strip()
    z = (zip_code or '').strip()
    matched = []
    for entry in LOCAL_OUTLET_CATALOG:
        if entry['state'] and st_low and entry['state'] != st_low:
            continue
        hit = (
            (z and any(z.startswith(p) for p in entry['zip_prefixes'])) or
            (county_low and county_low in entry['counties']) or
            (city_low and city_low in entry['cities'])
        )
        if hit:
            matched.extend(entry['feeds'])
    return matched


def build_feed_urls(scope, cfg, topic_index=0):
    """Return ordered list of (label, default_source, rss_url, per_feed_cap) direct-publisher feeds.

    Prioritizes authentic hometown local newspapers/radio/TV RSS feeds for Local
    scope (plus dynamic county/city Bing News queries), and direct open publisher
    RSS + Bing News (unwrapped direct URLs) across Country, State, and Topics.
    """
    cc = (cfg.get('country_code') or 'US').upper()
    if len(cc) != 2 or not cc.isalpha():
        cc = 'US'
    mkt = f'en-{cc}'
    country = cfg.get('country') or 'United States'
    state = cfg.get('state') or ''
    city = cfg.get('city') or ''
    zip_code = cfg.get('zip') or ''

    def bing_news(query):
        qs = urllib.parse.urlencode({'q': query, 'format': 'rss', 'mkt': mkt, 'setlang': 'en'})
        return f'https://www.bing.com/news/search?{qs}'

    if scope == 'country':
        return [
            (f'{country} Headlines', 'NPR News', 'https://feeds.npr.org/1001/rss.xml', 12),
            (
                f'{country} Headlines',
                'BBC News',
                'https://feeds.bbci.co.uk/news/world/us_and_canada/rss.xml' if cc == 'US'
                else 'https://feeds.bbci.co.uk/news/world/rss.xml',
                10,
            ),
            (f'{country} Headlines', '', bing_news(f'{country} top headlines'), 10),
        ]

    if scope == 'state':
        q_state = state or country
        feeds = []
        for src_name, direct_url in STATE_OUTLET_CATALOG.get(q_state.strip().lower(), []):
            feeds.append((f'{q_state} News', src_name, direct_url, 12))
        feeds.extend([
            (f'{q_state} News', '', bing_news(f'"{q_state}" news'), 12),
            (f'{q_state} News', '', bing_news(f'{q_state} state headlines today'), 10),
        ])
        return feeds

    if scope == 'local':
        feeds = []
        county = resolve_local_county(zip_code, city, state, cc)
        lbl = ', '.join(x for x in (city, state) if x) or (f'ZIP {zip_code}' if zip_code else 'Local News')

        # 1. User-configured custom local RSS feeds (optional in pulse-config.json)
        for custom in (cfg.get('local_feeds') or []):
            if isinstance(custom, dict) and custom.get('url'):
                feeds.append((lbl, str(custom.get('name') or 'Local'), str(custom['url']).strip(), 10))

        # 2. Direct hometown newspaper / local radio / local TV RSS feeds (highest priority)
        for src_name, direct_url in _match_local_outlets(zip_code, city, state, county):
            feeds.append((lbl, src_name, direct_url, 8))

        # 3. Hyper-local city & county Bing News queries (never generic statewide filler)
        if city and state:
            feeds.append((lbl, '', bing_news(f'"{city}" "{state}"'), 8))
        if county and state:
            c_clean = county if 'county' in county.lower() else f'{county} County'
            feeds.append((lbl, '', bing_news(f'"{c_clean}" "{state}"'), 8))
        elif zip_code and state and not feeds:
            feeds.append((lbl, '', bing_news(f'{zip_code} {state} local news'), 10))

        if not feeds:
            feeds.append(('Local News', 'NPR News', 'https://feeds.npr.org/1001/rss.xml', 15))
        return feeds

    if scope == 'topic':
        topics = cfg.get('topics') or []
        idx = max(0, min(4, int(topic_index)))
        topic = (topics[idx] if idx < len(topics) else '').strip()
        if not topic:
            return []
        feeds = []
        t_low = topic.lower()
        for kws, src_name, direct_url in DIRECT_TOPIC_FEEDS:
            if any(k in t_low for k in kws):
                feeds.append((topic, src_name, direct_url, 12))
        feeds.extend([
            (topic, '', bing_news(f'{topic} news'), 12),
            (topic, '', bing_news(f'{topic} latest headlines'), 10),
        ])
        return feeds

    return []


def _fetch_single_feed(entry):
    label, default_src, url, cap = entry
    try:
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=7) as resp:
            xml_bytes = resp.read(4 * 1024 * 1024)
        items = parse_rss_items(xml_bytes, limit=cap, default_source=default_src)
        return label, items, ''
    except Exception as exc:
        return label, [], f'{exc.__class__.__name__}: {exc}'


def fetch_feed(scope, topic_index=0, force_refresh=False):
    cfg = read_config()
    local_feeds_key = tuple(
        json.dumps(x, sort_keys=True) if isinstance(x, (dict, list)) else str(x)
        for x in (cfg.get('local_feeds') or [])
    )
    cache_key = (
        scope,
        int(topic_index),
        cfg.get('zip', ''),
        cfg.get('city', ''),
        cfg.get('state', ''),
        cfg.get('country', ''),
        tuple(cfg.get('topics') or []),
        local_feeds_key,
    )
    now = time.monotonic()
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _FEED_CACHE.get(cache_key)
            if cached and (now - cached[0]) < CACHE_TTL_SEC:
                return cached[1]

    candidates = build_feed_urls(scope, cfg, topic_index)
    if not candidates:
        return {
            'ok': True,
            'scope': scope,
            'topicIndex': int(topic_index),
            'label': 'Unassigned Tab',
            'items': [],
            'fetchedAt': datetime.datetime.now().strftime('%H:%M:%S'),
            'emptyReason': 'No topic configured for this tab. Click Configure PULSE to set it.',
        }

    # Fetch all candidate feeds concurrently for fast response (~1-3s total)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
        futs = [pool.submit(_fetch_single_feed, c) for c in candidates]
        for f in futs:
            results.append(f.result())

    last_err = ''
    used_label = candidates[0][0]
    buckets = []
    for label, items, err in results:
        if err:
            last_err = err
        if items:
            if not buckets:
                used_label = label
            items.sort(key=lambda x: x.get('published_ts', 0.0), reverse=True)
            buckets.append(items)

    # Priority round-robin interleave across feeds so high-volume regional TV feeds
    # never drown out hometown newspapers (e.g. West Plains Daily Quill, Ozark Radio News).
    merged_items = []
    seen_keys = set()
    max_len = max((len(b) for b in buckets), default=0)
    for rank in range(max_len):
        for bucket in buckets:
            if rank >= len(bucket):
                continue
            it = bucket[rank]
            norm_title = re.sub(r'[^a-z0-9]+', '', it['title'].lower())[:56]
            key = norm_title or it['link'].lower()
            if key in seen_keys:
                continue
            seen_keys.add(key)
            merged_items.append(it)
            if len(merged_items) >= 30:
                break
        if len(merged_items) >= 30:
            break

    for it in merged_items:
        it.pop('published_ts', None)

    payload = {
        'ok': bool(merged_items) or not last_err,
        'scope': scope,
        'topicIndex': int(topic_index),
        'label': used_label,
        'items': merged_items,
        'fetchedAt': datetime.datetime.now().strftime('%H:%M:%S'),
        'error': '' if merged_items else last_err,
    }
    if merged_items:
        with _CACHE_LOCK:
            if len(_FEED_CACHE) >= _FEED_CACHE_MAX:
                oldest = min(_FEED_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _FEED_CACHE.pop(oldest, None)
            _FEED_CACHE[cache_key] = (now, payload)
    return payload


def render_page_html(scope, cfg):
    country = cfg.get('country') or 'United States'
    state = cfg.get('state') or 'State'
    city = cfg.get('city') or ''
    zip_code = cfg.get('zip') or ''
    local_label = ', '.join(x for x in (city, state) if x) or (f'ZIP {zip_code}' if zip_code else 'Local Area')
    theme = cfg.get('theme') or DEFAULT_THEME

    meta_map = {
        'country': (
            f'J_OS PULSE WS1 — {country} Headlines',
            'WS 1  •  COUNTRY HEADLINES',
            f'{country} Headlines',
            f'National top stories for {country}',
        ),
        'state': (
            f'J_OS PULSE WS2 — {state} News',
            'WS 2  •  STATE NEWS',
            f'{state} News',
            f'Statewide coverage across {state}',
        ),
        'local': (
            f'J_OS PULSE WS3 — {local_label} Local',
            'WS 3  •  LOCAL NEWS',
            f'{local_label} Local News',
            f'Local dispatches for {local_label}' + (f' ({zip_code})' if zip_code else ''),
        ),
        'topics': (
            'J_OS PULSE WS4 — Topic Tabs',
            'WS 4  •  5-TOPIC TABS',
            'PULSE Topic Feeds',
            'Five dedicated tabs — one per custom topic (keys 1–5 switch tabs)',
        ),
    }
    doc_title, badge, heading, subtitle = meta_map[scope]
    accent = theme.get('theme-accent-color', '#55e6ff')
    text_col = theme.get('theme-text-color', '#e7fbff')
    card_bg = theme.get('theme-widget-bg', 'rgba(5, 15, 23, 0.90)')
    topics_json = json.dumps(cfg.get('topics') or ['', '', '', '', '']).replace('<', '\\u003c')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(doc_title)}</title>
<style>
  :root {{
    --accent: {html.escape(accent)};
    --text: {html.escape(text_col)};
    --card-bg: {html.escape(card_bg)};
    --bg: color-mix(in srgb, var(--card-bg) 52%, #000000);
    --menu-bg: color-mix(in srgb, var(--card-bg) 96%, #000000);
    --muted: color-mix(in srgb, var(--text) 64%, transparent);
    --border: color-mix(in srgb, var(--accent) 28%, transparent);
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    height: 100%;
    background: radial-gradient(circle at top right, color-mix(in srgb, var(--accent) 12%, transparent), transparent 48%), var(--bg);
    color: var(--text);
    font-family: system-ui, -apple-system, 'Ubuntu', 'Cantarell', sans-serif;
    overflow: hidden;
  }}
  .shell {{
    display: flex;
    flex-direction: column;
    height: 100vh;
    padding: 14px 16px;
    gap: 10px;
  }}
  .topbar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 16px;
    border-radius: 14px;
    background: var(--card-bg);
    border: 1px solid var(--border);
    flex-shrink: 0;
  }}
  .badge {{
    color: var(--accent);
    font-size: 10.5px;
    font-weight: 800;
    letter-spacing: 1.4px;
    text-transform: uppercase;
  }}
  h1 {{
    margin: 2px 0 0;
    font-size: 18px;
    font-weight: 800;
    letter-spacing: 0.3px;
  }}
  .sub {{
    margin: 2px 0 0;
    font-size: 12px;
    color: var(--muted);
  }}
  .actions {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-shrink: 0;
  }}
  .btn {{
    appearance: none;
    cursor: pointer;
    border-radius: 9px;
    padding: 7px 12px;
    font-size: 12px;
    font-weight: 700;
    color: var(--text);
    background: color-mix(in srgb, var(--accent) 12%, transparent);
    border: 1px solid var(--border);
    transition: background 0.15s, border-color 0.15s;
  }}
  .btn:hover {{
    background: color-mix(in srgb, var(--accent) 26%, transparent);
    border-color: var(--accent);
  }}
  .btn-accent {{
    color: #061016;
    background: var(--accent);
    border-color: var(--accent);
  }}
  .btn-accent:hover {{
    filter: brightness(1.12);
  }}
  .tabs {{
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 8px;
    flex-shrink: 0;
  }}
  .tab {{
    appearance: none;
    cursor: pointer;
    border-radius: 11px;
    padding: 9px 8px;
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 0.4px;
    color: var(--text);
    background: var(--card-bg);
    border: 1px solid var(--border);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    text-align: center;
    transition: background 0.15s, border-color 0.15s, color 0.15s;
  }}
  .tab:hover {{
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 18%, transparent);
  }}
  .tab.active {{
    color: #061016;
    background: var(--accent);
    border-color: var(--accent);
    box-shadow: 0 0 14px color-mix(in srgb, var(--accent) 32%, transparent);
  }}
  .tab.empty {{
    opacity: 0.48;
  }}
  .toolbar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-shrink: 0;
  }}
  .search {{
    flex: 1;
    max-width: 340px;
    padding: 7px 11px;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: rgba(0, 0, 0, 0.35);
    color: var(--text);
    font-size: 12.5px;
    outline: none;
  }}
  .search:focus {{
    border-color: var(--accent);
  }}
  .meta-line {{
    font-family: monospace;
    font-size: 11.5px;
    color: var(--muted);
  }}
  .feed {{
    flex: 1;
    overflow-y: auto;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
    align-content: start;
    gap: 10px;
    padding-right: 4px;
  }}
  .feed::-webkit-scrollbar {{ width: 7px; }}
  .feed::-webkit-scrollbar-thumb {{
    background: color-mix(in srgb, var(--accent) 30%, transparent);
    border-radius: 99px;
  }}
  .card {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 13px 14px;
    border-radius: 13px;
    background: var(--card-bg);
    border: 1px solid var(--border);
    text-decoration: none;
    color: inherit;
    transition: transform 0.12s, border-color 0.12s, background 0.12s;
  }}
  .card:hover {{
    transform: translateY(-1px);
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 14%, var(--card-bg));
  }}
  .card-meta {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-size: 11px;
    font-weight: 700;
    color: var(--accent);
    letter-spacing: 0.3px;
  }}
  .card-age {{
    color: var(--muted);
    font-family: monospace;
    font-weight: 600;
  }}
  .card-title {{
    font-size: 14px;
    font-weight: 700;
    line-height: 1.35;
    color: var(--text);
  }}
  .card-desc {{
    font-size: 12px;
    line-height: 1.4;
    color: var(--muted);
  }}
  .state-box {{
    grid-column: 1 / -1;
    padding: 36px 20px;
    text-align: center;
    border-radius: 14px;
    background: var(--card-bg);
    border: 1px dashed var(--border);
    color: var(--muted);
    font-size: 13.5px;
  }}
  /* Right-click article context menu */
  .ctx-menu {{
    position: fixed;
    z-index: 9999;
    min-width: 220px;
    padding: 6px;
    border-radius: 12px;
    background: var(--menu-bg);
    border: 1px solid var(--accent);
    box-shadow: 0 14px 36px rgba(0, 0, 0, 0.72);
    display: none;
    flex-direction: column;
    gap: 2px;
  }}
  .ctx-menu.open {{ display: flex; }}
  .ctx-item {{
    position: relative;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    width: 100%;
    border: none;
    border-radius: 8px;
    padding: 8px 11px;
    background: transparent;
    color: var(--text);
    font-size: 12.5px;
    font-weight: 600;
    text-align: left;
    cursor: pointer;
  }}
  .ctx-item:hover, .ctx-item:focus, .ctx-sub-wrap.open > .ctx-item {{
    background: color-mix(in srgb, var(--accent) 22%, transparent);
    color: #ffffff;
    outline: none;
  }}
  .ctx-sep {{
    height: 1px;
    margin: 4px 6px;
    background: var(--border);
  }}
  .ctx-sub-wrap {{ position: relative; }}
  .ctx-submenu {{
    position: absolute;
    top: -6px;
    left: 100%;
    margin-left: 2px;
    min-width: 210px;
    max-height: 70vh;
    overflow-y: auto;
    padding: 6px;
    border-radius: 12px;
    background: var(--menu-bg);
    border: 1px solid var(--accent);
    box-shadow: 0 14px 36px rgba(0, 0, 0, 0.72);
    display: none;
    flex-direction: column;
    gap: 2px;
    z-index: 10001;
  }}
  /* Invisible hover corridor so moving diagonally from "Open With" to submenu never loses hover */
  .ctx-submenu::before {{
    content: '';
    position: absolute;
    top: -12px;
    bottom: -12px;
    left: -16px;
    width: 18px;
  }}
  .ctx-submenu.flip-left {{ left: auto; right: 100%; margin-left: 0; margin-right: 2px; }}
  .ctx-submenu.flip-left::before {{ left: auto; right: -16px; }}
  .ctx-sub-wrap.open > .ctx-submenu {{ display: flex; }}
  .toast {{
    position: fixed;
    bottom: 18px;
    left: 50%;
    transform: translateX(-50%);
    z-index: 10000;
    padding: 8px 16px;
    border-radius: 999px;
    background: var(--menu-bg);
    border: 1px solid var(--accent);
    color: var(--text);
    font-size: 12px;
    font-weight: 700;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.18s;
  }}
  .toast.show {{ opacity: 1; }}
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div>
      <div class="badge">{html.escape(badge)}</div>
      <h1 id="heading">{html.escape(heading)}</h1>
      <div class="sub" id="subtitle">{html.escape(subtitle)}</div>
    </div>
    <div class="actions">
      <button class="btn" id="refreshBtn">↻ Refresh</button>
      <button class="btn btn-accent" id="setupBtn">⚙ Configure PULSE</button>
    </div>
  </header>

  {"<nav class='tabs' id='tabs'></nav>" if scope == 'topics' else ""}

  <div class="toolbar">
    <input class="search" id="filterInput" type="search" placeholder="Filter headlines…">
    <div class="meta-line" id="statusLine">Loading live feed…</div>
  </div>

  <main class="feed" id="feed">
    <div class="state-box">Fetching latest headlines…</div>
  </main>
</div>

<div class="ctx-menu" id="ctxMenu" role="menu">
  <button class="ctx-item" id="ctxOpen" role="menuitem"><span>↗ Open</span></button>
  <div class="ctx-sub-wrap" id="ctxOpenWithWrap">
    <button class="ctx-item" id="ctxOpenWithBtn" role="menuitem" aria-haspopup="true">
      <span>🌐 Open With</span><span>▸</span>
    </button>
    <div class="ctx-submenu" id="ctxBrowsers" role="menu"></div>
  </div>
  <div class="ctx-sep"></div>
  <button class="ctx-item" id="ctxCopyLink" role="menuitem"><span>📋 Copy Link</span></button>
  <button class="ctx-item" id="ctxSavePdf" role="menuitem"><span>📄 Save .PDF of Article…</span></button>
</div>
<div class="toast" id="toast"></div>

<script>
const SCOPE = {json.dumps(scope)};
const STATE_KEY = 'jos_pulse_state_' + SCOPE;
let TOPICS = {topics_json};
let ACTIVE_TAB = 0;
let CURRENT_ITEMS = [];
let SAVED_SCROLL = 0;
try {{
  const saved = JSON.parse(localStorage.getItem(STATE_KEY) || '{{}}');
  if (Number.isInteger(saved.tab) && saved.tab >= 0 && saved.tab < 5) ACTIVE_TAB = saved.tab;
  if (typeof saved.scroll === 'number' && saved.scroll > 0) SAVED_SCROLL = saved.scroll;
  if (typeof saved.filter === 'string' && saved.filter) {{
    const fi = document.getElementById('filterInput');
    if (fi) fi.value = saved.filter;
  }}
}} catch (_) {{}}

function persistViewState() {{
  try {{
    const feed = document.getElementById('feed');
    const fi = document.getElementById('filterInput');
    localStorage.setItem(STATE_KEY, JSON.stringify({{
      tab: ACTIVE_TAB,
      scroll: feed ? feed.scrollTop : 0,
      filter: fi ? fi.value : '',
    }}));
  }} catch (_) {{}}
}}

function esc(s) {{
  const d = document.createElement('div');
  d.textContent = s || '';
  return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}}

function renderTabs() {{
  const nav = document.getElementById('tabs');
  if (!nav) return;
  nav.innerHTML = '';
  for (let i = 0; i < 5; i++) {{
    const name = (TOPICS[i] || '').trim();
    const btn = document.createElement('button');
    btn.className = 'tab' + (i === ACTIVE_TAB ? ' active' : '') + (!name ? ' empty' : '');
    btn.textContent = name ? `${{i + 1}}. ${{name}}` : `${{i + 1}}. (Empty)`;
    btn.title = name || 'Unassigned topic tab';
    btn.onclick = () => {{
      ACTIVE_TAB = i;
      SAVED_SCROLL = 0;
      persistViewState();
      renderTabs();
      loadFeed(false);
    }};
    nav.appendChild(btn);
  }}
}}

function renderItems() {{
  const feed = document.getElementById('feed');
  const q = (document.getElementById('filterInput').value || '').trim().toLowerCase();
  const filtered = q
    ? CURRENT_ITEMS.filter(it =>
        (it.title || '').toLowerCase().includes(q) ||
        (it.source || '').toLowerCase().includes(q) ||
        (it.summary || '').toLowerCase().includes(q))
    : CURRENT_ITEMS;

  if (!filtered.length) {{
    feed.innerHTML = '<div class="state-box">No matching headlines found.</div>';
    return;
  }}
  feed.innerHTML = filtered.map(it => {{
    const safeHref = /^https?:\\/\\//i.test(String(it.link || '')) ? esc(it.link) : '#';
    return `
    <a class="card" href="${{safeHref}}" data-url="${{safeHref}}" data-title="${{esc(it.title)}}" data-source="${{esc(it.source)}}" target="_blank" rel="noopener noreferrer">
      <div class="card-meta">
        <span>${{esc(it.source)}}</span>
        <span class="card-age">${{esc(it.age)}}</span>
      </div>
      <div class="card-title">${{esc(it.title)}}</div>
      ${{it.summary ? `<div class="card-desc">${{esc(it.summary)}}</div>` : ''}}
    </a>
  `;
  }}).join('');
}}

let AVAILABLE_BROWSERS = [];
let CTX_TARGET = null;
let TOAST_TIMER = 0;
let SUB_CLOSE_TIMER = 0;
let FEED_REQ_SEQ = 0;
let SCROLL_SAVE_TIMER = 0;

function persistViewStateDebounced() {{
  if (SCROLL_SAVE_TIMER) clearTimeout(SCROLL_SAVE_TIMER);
  SCROLL_SAVE_TIMER = setTimeout(() => {{
    SCROLL_SAVE_TIMER = 0;
    persistViewState();
  }}, 150);
}}

function clearSubCloseTimer() {{
  if (SUB_CLOSE_TIMER) {{
    clearTimeout(SUB_CLOSE_TIMER);
    SUB_CLOSE_TIMER = 0;
  }}
}}

function positionSubmenu() {{
  const wrap = document.getElementById('ctxOpenWithWrap');
  const sub = document.getElementById('ctxBrowsers');
  const menu = document.getElementById('ctxMenu');
  if (!wrap || !sub || !menu) return;
  sub.style.top = '-6px';
  const menuRect = menu.getBoundingClientRect();
  const subW = Math.max(210, sub.offsetWidth || 210);
  const flipLeft = (menuRect.right + subW + 10) > window.innerWidth && (menuRect.left - subW - 10) >= 0;
  sub.classList.toggle('flip-left', flipLeft);
  const wrapRect = wrap.getBoundingClientRect();
  const subH = sub.offsetHeight || 160;
  const maxBottom = window.innerHeight - 10;
  if (wrapRect.top - 6 + subH > maxBottom) {{
    const shift = Math.max(-(wrapRect.top - 8), maxBottom - (wrapRect.top - 6 + subH));
    sub.style.top = Math.round(-6 + shift) + 'px';
  }}
}}

function openSubmenu() {{
  clearSubCloseTimer();
  const wrap = document.getElementById('ctxOpenWithWrap');
  if (!wrap) return;
  wrap.classList.add('open');
  positionSubmenu();
}}

function scheduleCloseSubmenu() {{
  clearSubCloseTimer();
  SUB_CLOSE_TIMER = setTimeout(() => {{
    SUB_CLOSE_TIMER = 0;
    const wrap = document.getElementById('ctxOpenWithWrap');
    if (wrap) wrap.classList.remove('open');
  }}, 240);
}}

function closeSubmenuNow() {{
  clearSubCloseTimer();
  const wrap = document.getElementById('ctxOpenWithWrap');
  if (wrap) wrap.classList.remove('open');
}}

function showToast(msg) {{
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  if (TOAST_TIMER) clearTimeout(TOAST_TIMER);
  TOAST_TIMER = setTimeout(() => el.classList.remove('show'), 2800);
}}

async function loadBrowsers() {{
  try {{
    const r = await fetch('/api/browsers', {{cache: 'no-store'}});
    const data = await r.json();
    if (Array.isArray(data.browsers)) AVAILABLE_BROWSERS = data.browsers;
  }} catch (_) {{}}
}}
loadBrowsers();

function closeCtxMenu() {{
  closeSubmenuNow();
  const m = document.getElementById('ctxMenu');
  if (m) m.classList.remove('open');
  CTX_TARGET = null;
}}

function openArticle(url, browserId = '') {{
  if (!/^https?:\\/\\//i.test(url || '')) return;
  fetch('/api/open', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json', 'X-JOS-Pulse': '1'}},
    body: JSON.stringify({{url, browser_id: browserId}}),
  }}).catch(() => window.open(url, '_blank', 'noopener,noreferrer'));
}}

async function copyArticleLink(url) {{
  try {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      await navigator.clipboard.writeText(url);
      showToast('Copied article link');
      return;
    }}
  }} catch (_) {{}}
  const ta = document.createElement('textarea');
  ta.value = url;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {{ document.execCommand('copy'); showToast('Copied article link'); }}
  catch (_) {{ showToast('Could not copy link'); }}
  document.body.removeChild(ta);
}}

async function saveArticlePdf(target) {{
  if (!target || !/^https?:\\/\\//i.test(target.url || '')) return;
  showToast('Choose PDF save location…');
  try {{
    const res = await fetch('/api/save-pdf', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json', 'X-JOS-Pulse': '1'}},
      body: JSON.stringify({{url: target.url, title: target.title || '', source: target.source || ''}}),
    }});
    const data = await res.json();
    if (!data.ok) showToast('PDF error: ' + (data.error || 'failed'));
  }} catch (err) {{
    showToast('PDF request failed: ' + err);
  }}
}}

document.getElementById('feed').addEventListener('click', ev => {{
  const card = ev.target && ev.target.closest ? ev.target.closest('a.card') : null;
  if (!card) return;
  const href = card.getAttribute('href') || '';
  if (!/^https?:\\/\\//i.test(href)) return;
  ev.preventDefault();
  closeCtxMenu();
  openArticle(href, '');
}});

document.getElementById('feed').addEventListener('contextmenu', async ev => {{
  const card = ev.target && ev.target.closest ? ev.target.closest('a.card') : null;
  if (!card) return;
  const url = card.getAttribute('href') || '';
  if (!/^https?:\\/\\//i.test(url)) return;
  ev.preventDefault();

  if (!AVAILABLE_BROWSERS.length) await loadBrowsers();
  CTX_TARGET = {{
    url,
    title: card.dataset.title || '',
    source: card.dataset.source || '',
  }};

  const sub = document.getElementById('ctxBrowsers');
  sub.innerHTML = '';
  if (!AVAILABLE_BROWSERS.length) {{
    const b = document.createElement('button');
    b.className = 'ctx-item';
    b.textContent = 'Default Browser';
    b.onclick = () => {{ const t = CTX_TARGET; closeCtxMenu(); if (t) openArticle(t.url, ''); }};
    sub.appendChild(b);
  }} else {{
    for (const br of AVAILABLE_BROWSERS) {{
      const b = document.createElement('button');
      b.className = 'ctx-item';
      b.textContent = br.name;
      b.onclick = () => {{ const t = CTX_TARGET; closeCtxMenu(); if (t) openArticle(t.url, br.id); }};
      sub.appendChild(b);
    }}
  }}

  const menu = document.getElementById('ctxMenu');
  closeSubmenuNow();
  menu.classList.add('open');
  const mw = menu.offsetWidth || 225;
  const mh = menu.offsetHeight || 170;
  const x = Math.min(ev.clientX, Math.max(8, window.innerWidth - mw - 10));
  const y = Math.min(ev.clientY, Math.max(8, window.innerHeight - mh - 10));
  menu.style.left = x + 'px';
  menu.style.top = y + 'px';
  sub.classList.toggle('flip-left', (x + mw + 220) > window.innerWidth);
}});

document.getElementById('ctxOpen').onclick = () => {{
  const t = CTX_TARGET; closeCtxMenu();
  if (t) openArticle(t.url, '');
}};
document.getElementById('ctxOpen').addEventListener('mouseenter', closeSubmenuNow);
document.getElementById('ctxCopyLink').addEventListener('mouseenter', closeSubmenuNow);
document.getElementById('ctxSavePdf').addEventListener('mouseenter', closeSubmenuNow);

const ctxOpenWithWrap = document.getElementById('ctxOpenWithWrap');
const ctxBrowsersEl = document.getElementById('ctxBrowsers');
ctxOpenWithWrap.addEventListener('mouseenter', openSubmenu);
ctxOpenWithWrap.addEventListener('mouseleave', scheduleCloseSubmenu);
ctxBrowsersEl.addEventListener('mouseenter', openSubmenu);
ctxBrowsersEl.addEventListener('mouseleave', scheduleCloseSubmenu);

document.getElementById('ctxOpenWithBtn').onclick = ev => {{
  ev.stopPropagation();
  if (ctxOpenWithWrap.classList.contains('open')) closeSubmenuNow();
  else openSubmenu();
}};
document.getElementById('ctxOpenWithBtn').addEventListener('keydown', ev => {{
  if (ev.key === 'ArrowRight' || ev.key === 'Enter' || ev.key === ' ') {{
    ev.preventDefault();
    openSubmenu();
    const first = ctxBrowsersEl.querySelector('.ctx-item');
    if (first) first.focus();
  }}
}});
ctxBrowsersEl.addEventListener('keydown', ev => {{
  if (ev.key === 'ArrowLeft') {{
    ev.preventDefault();
    closeSubmenuNow();
    document.getElementById('ctxOpenWithBtn').focus();
  }}
}});
document.getElementById('ctxCopyLink').onclick = () => {{
  const t = CTX_TARGET; closeCtxMenu();
  if (t) copyArticleLink(t.url);
}};
document.getElementById('ctxSavePdf').onclick = () => {{
  const t = CTX_TARGET; closeCtxMenu();
  if (t) saveArticlePdf(t);
}};

document.addEventListener('click', ev => {{
  const menu = document.getElementById('ctxMenu');
  if (menu && menu.classList.contains('open') && !menu.contains(ev.target)) closeCtxMenu();
}});
document.addEventListener('keydown', ev => {{ if (ev.key === 'Escape') closeCtxMenu(); }});
document.getElementById('feed').addEventListener('scroll', closeCtxMenu, {{passive: true}});
window.addEventListener('blur', closeCtxMenu);

async function syncLiveConfig() {{
  try {{
    const res = await fetch('/api/config', {{cache: 'no-store'}});
    if (!res.ok) return;
    const cfg = await res.json();
    const th = cfg.theme || {{}};
    const root = document.documentElement.style;
    if (th['theme-accent-color']) root.setProperty('--accent', th['theme-accent-color']);
    if (th['theme-text-color']) root.setProperty('--text', th['theme-text-color']);
    if (th['theme-widget-bg']) root.setProperty('--card-bg', th['theme-widget-bg']);
    if (SCOPE === 'topics' && Array.isArray(cfg.topics)) {{
      const next = cfg.topics.slice(0, 5);
      while (next.length < 5) next.push('');
      if (JSON.stringify(next) !== JSON.stringify(TOPICS)) {{
        TOPICS = next;
        renderTabs();
      }}
    }}
  }} catch (_) {{}}
}}

async function loadFeed(force = false) {{
  const reqId = ++FEED_REQ_SEQ;
  const status = document.getElementById('statusLine');
  const feed = document.getElementById('feed');
  status.textContent = force ? 'Refreshing live feed…' : 'Loading feed…';
  try {{
    const params = new URLSearchParams({{
      scope: SCOPE === 'topics' ? 'topic' : SCOPE,
      index: String(ACTIVE_TAB),
      refresh: force ? '1' : '0',
    }});
    const res = await fetch('/api/feed?' + params.toString(), {{cache: 'no-store'}});
    const data = await res.json();
    if (reqId !== FEED_REQ_SEQ) return;
    if (data.emptyReason) {{
      CURRENT_ITEMS = [];
      feed.innerHTML = `<div class="state-box">${{esc(data.emptyReason)}}</div>`;
      status.textContent = 'Tab not configured';
      return;
    }}
    if (data.error && (!data.items || !data.items.length)) {{
      CURRENT_ITEMS = [];
      feed.innerHTML = `<div class="state-box">Could not load live feed (${{esc(data.error)}}). Check internet connection and click Refresh.</div>`;
      status.textContent = 'Offline / feed error';
      return;
    }}
    CURRENT_ITEMS = data.items || [];
    renderItems();
    if (SAVED_SCROLL > 0) {{
      feed.scrollTop = SAVED_SCROLL;
      SAVED_SCROLL = 0;
    }}
    status.textContent = `${{CURRENT_ITEMS.length}} stories  •  ${{data.label || ''}}  •  updated ${{data.fetchedAt || ''}}`;
  }} catch (err) {{
    if (reqId !== FEED_REQ_SEQ) return;
    feed.innerHTML = `<div class="state-box">Feed request failed: ${{esc(String(err))}}</div>`;
    status.textContent = 'Request error';
  }}
}}

document.getElementById('refreshBtn').onclick = () => {{ syncLiveConfig(); loadFeed(true); }};
document.getElementById('filterInput').oninput = () => {{
  persistViewState();
  renderItems();
}};
document.getElementById('feed').addEventListener('scroll', persistViewStateDebounced, {{passive: true}});
window.addEventListener('focus', () => {{ syncLiveConfig(); loadBrowsers(); }});
document.getElementById('setupBtn').onclick = async () => {{
  await fetch('/api/reconfigure', {{method: 'POST', headers: {{'X-JOS-Pulse': '1'}}}});
}};

if (SCOPE === 'topics') {{
  if (!(TOPICS[ACTIVE_TAB] || '').trim()) {{
    const firstNonEmpty = TOPICS.findIndex(t => (t || '').trim().length > 0);
    if (firstNonEmpty >= 0) ACTIVE_TAB = firstNonEmpty;
  }}
  renderTabs();
  window.addEventListener('keydown', ev => {{
    if (document.activeElement && document.activeElement.tagName === 'INPUT') return;
    if (ev.key >= '1' && ev.key <= '5') {{
      ACTIVE_TAB = Number(ev.key) - 1;
      SAVED_SCROLL = 0;
      persistViewState();
      renderTabs();
      loadFeed(false);
    }}
  }});
}}

loadFeed(false);
setInterval(() => loadFeed(false), 300000);
</script>
</body>
</html>
"""


class PulseHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Quiet stdout/stderr unless debugging
        pass

    def _send(self, status, body, content_type):
        data = body.encode('utf-8') if isinstance(body, str) else body
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip('/') or '/country'
        qs = urllib.parse.parse_qs(parsed.query)

        if path == '/api/health':
            cfg = read_config()
            self._send(200, json.dumps({
                'ok': True,
                'port': self.server.server_port,
                'configured': bool(cfg.get('configured')),
                'mtime': _SCRIPT_MTIME,
                'pid': os.getpid(),
            }), 'application/json; charset=utf-8')
            return

        if path == '/api/config':
            self._send(200, json.dumps(read_config()), 'application/json; charset=utf-8')
            return

        if path == '/api/browsers':
            browsers = [{'id': b['id'], 'name': b['name']} for b in discover_system_browsers()]
            self._send(200, json.dumps({'ok': True, 'browsers': browsers}), 'application/json; charset=utf-8')
            return

        if path == '/api/feed':
            scope = (qs.get('scope', ['country'])[0] or 'country').lower()
            if scope not in ('country', 'state', 'local', 'topic'):
                self._send(400, json.dumps({'ok': False, 'error': 'Invalid scope'}), 'application/json; charset=utf-8')
                return
            try:
                idx = int(qs.get('index', ['0'])[0])
            except ValueError:
                idx = 0
            force = qs.get('refresh', ['0'])[0] == '1'
            payload = fetch_feed(scope, topic_index=idx, force_refresh=force)
            self._send(200, json.dumps(payload), 'application/json; charset=utf-8')
            return

        route_map = {
            '/country': 'country',
            '/state': 'state',
            '/local': 'local',
            '/topics': 'topics',
        }
        if path in route_map:
            cfg = read_config()
            self._send(200, render_page_html(route_map[path], cfg), 'text/html; charset=utf-8')
            return

        self._send(404, 'Not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        port = self.server.server_port
        allowed_origins = {f'http://127.0.0.1:{port}', f'http://localhost:{port}'}
        origin = (self.headers.get('Origin') or '').strip()

        def _check_csrf():
            if origin and origin not in allowed_origins:
                self._send(403, json.dumps({'ok': False, 'error': 'Forbidden origin'}), 'application/json; charset=utf-8')
                return False
            if self.headers.get('X-JOS-Pulse') != '1':
                self._send(403, json.dumps({'ok': False, 'error': 'Missing X-JOS-Pulse header'}), 'application/json; charset=utf-8')
                return False
            return True

        if parsed.path == '/api/open':
            if not _check_csrf():
                return
            try:
                clen = min(8192, max(0, int(self.headers.get('Content-Length') or 0)))
                body = json.loads(self.rfile.read(clen).decode('utf-8')) if clen else {}
                target_url = str(body.get('url') or '').strip()
                browser_id = str(body.get('browser_id') or '').strip()
                scheme = (urllib.parse.urlsplit(target_url).scheme or '').lower()
                if scheme not in ('http', 'https'):
                    self._send(400, json.dumps({'ok': False, 'error': 'Invalid URL'}), 'application/json; charset=utf-8')
                    return
                browser_cmd = None
                if browser_id:
                    for b in discover_system_browsers():
                        if b['id'] == browser_id:
                            browser_cmd = list(b.get('argv') or [b['exec']]) + [target_url]
                            break
                if not browser_cmd:
                    for cand in ('/usr/bin/google-chrome-stable', '/usr/bin/google-chrome', '/usr/bin/microsoft-edge-stable', shutil.which('xdg-open')):
                        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                            browser_cmd = [cand, target_url]
                            break
                if not browser_cmd:
                    browser_cmd = ['xdg-open', target_url]
                subprocess.Popen(
                    browser_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._send(200, json.dumps({'ok': True}), 'application/json; charset=utf-8')
            except Exception as exc:
                self._send(500, json.dumps({'ok': False, 'error': str(exc)}), 'application/json; charset=utf-8')
            return

        if parsed.path == '/api/save-pdf':
            if not _check_csrf():
                return
            try:
                clen = min(8192, max(0, int(self.headers.get('Content-Length') or 0)))
                body = json.loads(self.rfile.read(clen).decode('utf-8')) if clen else {}
                target_url = str(body.get('url') or '').strip()
                title = str(body.get('title') or '').strip()[:240]
                source = str(body.get('source') or '').strip()[:120]
                scheme = (urllib.parse.urlsplit(target_url).scheme or '').lower()
                if scheme not in ('http', 'https'):
                    self._send(400, json.dumps({'ok': False, 'error': 'Invalid URL'}), 'application/json; charset=utf-8')
                    return
                pdf_script = os.path.join(EXT_DIR, 'pulse-pdf-helper.py')
                subprocess.Popen(
                    ['/usr/bin/python3', pdf_script, '--url', target_url, '--title', title, '--source', source],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._send(200, json.dumps({'ok': True}), 'application/json; charset=utf-8')
            except Exception as exc:
                self._send(500, json.dumps({'ok': False, 'error': str(exc)}), 'application/json; charset=utf-8')
            return

        if parsed.path == '/api/reconfigure':
            if not _check_csrf():
                return
            helper_bin = shutil.which('j-os-pulse-bootstrap')
            cmd = [helper_bin, '--force'] if helper_bin else [
                '/usr/bin/python3', os.path.join(EXT_DIR, 'pulse-bootstrap-helper.py'), '--force'
            ]
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._send(200, json.dumps({'ok': True}), 'application/json; charset=utf-8')
            except Exception as exc:
                self._send(500, json.dumps({'ok': False, 'error': str(exc)}), 'application/json; charset=utf-8')
            return
        self._send(404, 'Not found', 'text/plain; charset=utf-8')


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def port_is_listening(port):
    try:
        with socket.create_connection((HOST, port), timeout=0.4):
            return True
    except OSError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description='J_OS PULSE Local News Webapp Server')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    # Single-instance guard: exit cleanly if another PULSE server already owns the port
    if port_is_listening(args.port):
        return 0

    try:
        srv = ReusableThreadingHTTPServer((HOST, args.port), PulseHandler)
    except OSError as exc:
        print(f'j-os-pulse-server: bind {HOST}:{args.port} failed: {exc}', file=sys.stderr)
        return 0 if port_is_listening(args.port) else 1

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
