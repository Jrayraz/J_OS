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
import datetime
import email.utils
import html
import http.server
import json
import os
import re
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
_CACHE_LOCK = threading.Lock()
_GS_LOCK = threading.Lock()
_GS_SETTINGS = None
_GS_INIT_DONE = False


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


def parse_rss_items(xml_bytes, limit=28):
    items = []
    root = ET.fromstring(xml_bytes)
    for node in root.findall('.//item'):
        raw_title = (node.findtext('title') or '').strip()
        link = (node.findtext('link') or '').strip()
        pub_date = (node.findtext('pubDate') or '').strip()
        source_el = node.find('source')
        source = (source_el.text or '').strip() if source_el is not None and source_el.text else ''
        desc = strip_html(node.findtext('description') or '')

        # Google News titles often end with " - Source Name"
        title = raw_title
        if source and title.endswith(f' - {source}'):
            title = title[:-len(source) - 3].strip()
        elif not source and ' - ' in title:
            parts = title.rsplit(' - ', 1)
            if 2 <= len(parts[1]) <= 48:
                title, source = parts[0].strip(), parts[1].strip()

        if desc and title and desc.lower().startswith(title.lower()[:32]):
            desc = ''
        if len(desc) > 220:
            desc = desc[:219].rstrip() + '…'

        if not title or not link:
            continue
        link_scheme = (urllib.parse.urlsplit(link).scheme or '').lower()
        if link_scheme not in ('http', 'https'):
            continue
        items.append({
            'title': title,
            'link': link,
            'source': source or 'News',
            'published': pub_date,
            'age': format_relative_time(pub_date),
            'summary': desc,
        })
        if len(items) >= limit:
            break
    return items


def build_feed_urls(scope, cfg, topic_index=0):
    """Return ordered list of (label, rss_url) candidates for the requested scope."""
    cc = (cfg.get('country_code') or 'US').upper()
    if len(cc) != 2 or not cc.isalpha():
        cc = 'US'
    hl = f'en-{cc}'
    ceid = f'{cc}:en'
    country = cfg.get('country') or 'United States'
    state = cfg.get('state') or ''
    city = cfg.get('city') or ''
    zip_code = cfg.get('zip') or ''

    def gnews_search(query):
        qs = urllib.parse.urlencode({'q': query, 'hl': hl, 'gl': cc, 'ceid': ceid})
        return f'https://news.google.com/rss/search?{qs}'

    if scope == 'country':
        return [
            (f'{country} Headlines', f'https://news.google.com/rss?hl={hl}&gl={cc}&ceid={ceid}'),
            (f'{country} Top Stories', gnews_search(f'{country} top headlines when:3d')),
        ]
    if scope == 'state':
        q_state = state or country
        geo = urllib.parse.quote(q_state)
        return [
            (f'{q_state} News', f'https://news.google.com/rss/headlines/section/geo/{geo}?hl={hl}&gl={cc}&ceid={ceid}'),
            (f'{q_state} News', gnews_search(f'"{q_state}" news when:7d')),
        ]
    if scope == 'local':
        urls = []
        if city and state:
            geo = urllib.parse.quote(f'{city} {state}')
            urls.append((f'{city}, {state}', f'https://news.google.com/rss/headlines/section/geo/{geo}?hl={hl}&gl={cc}&ceid={ceid}'))
            urls.append((f'{city}, {state}', gnews_search(f'"{city}" "{state}" news when:14d')))
        if zip_code and state:
            urls.append((f'{zip_code} Area ({state})', gnews_search(f'{city} {state} {zip_code} local news when:30d'.strip())))
        if state:
            urls.append((f'{state} Regional', gnews_search(f'"{state}" local news when:7d')))
        if not urls:
            urls.append(('Local News', f'https://news.google.com/rss?hl={hl}&gl={cc}&ceid={ceid}'))
        return urls
    if scope == 'topic':
        topics = cfg.get('topics') or []
        idx = max(0, min(4, int(topic_index)))
        topic = (topics[idx] if idx < len(topics) else '').strip()
        if not topic:
            return []
        return [
            (topic, gnews_search(f'{topic} when:7d')),
            (topic, gnews_search(topic)),
        ]
    return []


def fetch_feed(scope, topic_index=0, force_refresh=False):
    cfg = read_config()
    cache_key = (
        scope,
        int(topic_index),
        cfg.get('zip', ''),
        cfg.get('city', ''),
        cfg.get('state', ''),
        cfg.get('country', ''),
        tuple(cfg.get('topics') or []),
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

    last_err = ''
    best_items = []
    used_label = candidates[0][0]
    for label, url in candidates:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as resp:
                xml_bytes = resp.read(1048576)
            items = parse_rss_items(xml_bytes, limit=30)
            used_label = label
            if items:
                best_items = items
                break
        except Exception as exc:
            last_err = f'{exc.__class__.__name__}: {exc}'
            continue

    payload = {
        'ok': bool(best_items) or not last_err,
        'scope': scope,
        'topicIndex': int(topic_index),
        'label': used_label,
        'items': best_items,
        'fetchedAt': datetime.datetime.now().strftime('%H:%M:%S'),
        'error': '' if best_items else last_err,
    }
    if best_items:
        with _CACHE_LOCK:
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
    --bg: #050d14;
    --muted: rgba(225, 246, 250, 0.62);
    --border: color-mix(in srgb, var(--accent) 28%, transparent);
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    height: 100%;
    background: radial-gradient(circle at top right, rgba(85, 230, 255, 0.08), transparent 45%), var(--bg);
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
    background: rgba(85, 230, 255, 0.10);
    border: 1px solid var(--border);
    transition: background 0.15s, border-color 0.15s;
  }}
  .btn:hover {{
    background: rgba(85, 230, 255, 0.24);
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
    background: rgba(85, 230, 255, 0.16);
  }}
  .tab.active {{
    color: #061016;
    background: var(--accent);
    border-color: var(--accent);
    box-shadow: 0 0 14px rgba(85, 230, 255, 0.28);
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
    background: rgba(85, 230, 255, 0.28);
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
    background: rgba(12, 32, 48, 0.96);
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
  return d.innerHTML;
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
    <a class="card" href="${{safeHref}}" target="_blank" rel="noopener noreferrer">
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

async function loadFeed(force = false) {{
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
    feed.innerHTML = `<div class="state-box">Feed request failed: ${{esc(String(err))}}</div>`;
    status.textContent = 'Request error';
  }}
}}

document.getElementById('refreshBtn').onclick = () => loadFeed(true);
document.getElementById('filterInput').oninput = () => {{
  persistViewState();
  renderItems();
}};
document.getElementById('feed').addEventListener('scroll', () => persistViewState(), {{passive: true}});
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
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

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
            }), 'application/json; charset=utf-8')
            return

        if path == '/api/config':
            self._send(200, json.dumps(read_config()), 'application/json; charset=utf-8')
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
        if parsed.path == '/api/reconfigure':
            # Local CSRF guard: reject foreign Origins and require custom same-origin header
            port = self.server.server_port
            allowed_origins = {f'http://127.0.0.1:{port}', f'http://localhost:{port}'}
            origin = (self.headers.get('Origin') or '').strip()
            if origin and origin not in allowed_origins:
                self._send(403, json.dumps({'ok': False, 'error': 'Forbidden origin'}), 'application/json; charset=utf-8')
                return
            if self.headers.get('X-JOS-Pulse') != '1':
                self._send(403, json.dumps({'ok': False, 'error': 'Missing X-JOS-Pulse header'}), 'application/json; charset=utf-8')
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
