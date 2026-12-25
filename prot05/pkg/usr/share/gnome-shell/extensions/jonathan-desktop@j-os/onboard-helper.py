#!/usr/bin/python3
"""J_OS Desktop First-Boot & Dynamic Webapp Onboarding Wizard.

Guides the user through:
  1. Understanding Google Chrome's role in J_OS and signing in.
  2. Understanding Google Chrome Beta's role in J_OS and signing in.
  3. Entering two custom URLs for Workspace 1 and Workspace 2 desktop webapps
     (never auto-assigned on fresh installs).
  4. Intelligently probing each URL (app name, icon, account/login detection,
     Chrome Beta PWA CRX detection), leading the user to sign into each site
     in Chrome Beta, generating a dynamic .desktop launcher, and attaching it
     to the J_OS desktop surface via GSettings.

Usage:
  onboard-helper.py --auto [--delay N]   # run on first login only
  onboard-helper.py --force              # always open wizard (Gear menu / Prefs)
"""

import argparse
import datetime
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(EXT_DIR, 'schemas')
SCHEMA_ID = 'org.gnome.shell.extensions.jonathan-desktop'
APP_ID = 'org.jos.Onboard'

STATE_DIR = os.path.join(
    os.environ.get('XDG_STATE_HOME', os.path.expanduser('~/.local/state')),
    'j-os-desktop',
)
ONBOARD_MARKER = os.path.join(STATE_DIR, 'onboarded')
APPS_DIR = os.path.expanduser('~/.local/share/applications')
ICONS_DIR = os.path.expanduser('~/.local/share/icons/hicolor/256x256/apps')
CHROME_BETA_PROFILE = os.path.expanduser('~/.config/google-chrome-beta/Default')

USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36'
)

CHROME_STABLE_BINS = (
    '/opt/google/chrome/google-chrome',
    'google-chrome-stable',
    'google-chrome',
)
CHROME_BETA_BINS = (
    '/opt/google/chrome-beta/google-chrome-beta',
    'google-chrome-beta',
)
FALLBACK_CHROMIUM_BINS = (
    'chromium',
    'chromium-browser',
    'brave-browser',
    'microsoft-edge',
)

LOGIN_PATH_RE = re.compile(
    r'(?:login|log-in|signin|sign-in|auth|oauth|sso|accounts?|session)',
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Pure helper functions (importable & unit-testable without a display)
# ---------------------------------------------------------------------------

def escape_markup(text):
    """Escape &, <, > for GTK / Adwaita Pango markup fields."""
    s = str(text or '')
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def find_browser(candidates):
    for cand in candidates:
        if os.path.isabs(cand):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def find_chrome_stable():
    return find_browser(CHROME_STABLE_BINS)


def find_chrome_beta():
    return find_browser(CHROME_BETA_BINS)


def find_webapp_browser():
    return find_chrome_beta() or find_chrome_stable() or find_browser(FALLBACK_CHROMIUM_BINS)


def normalize_url(raw):
    """Normalize a user-entered URL. Returns '' if blank, or raises ValueError."""
    text = (raw or '').strip()
    if not text:
        return ''
    if '://' not in text:
        text = 'https://' + text
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f'Unsupported URL scheme "{parsed.scheme}" (use http or https)')
    host = (parsed.hostname or '').strip().lower()
    if not host or (' ' in host) or ('.' not in host and host != 'localhost'):
        raise ValueError(f'Please enter a valid web address (got "{raw.strip()}")')
    path = parsed.path or '/'
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ''))


def default_name_from_url(url):
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or 'webapp').lower()
    if host.startswith('www.'):
        host = host[4:]
    parts = [p for p in host.split('.') if p]
    if len(parts) >= 2 and parts[-1] in ('com', 'org', 'net', 'io', 'ai', 'app', 'dev', 'co', 'gg', 'tv', 'me', 'fm'):
        label = parts[-2]
    else:
        label = parts[0] if parts else 'Webapp'
    label = re.sub(r'[-_]+', ' ', label).strip()
    return label.title() if label else 'Webapp'


def clean_title_name(raw_title, fallback):
    title = re.sub(r'\s+', ' ', (raw_title or '')).strip()
    if not title:
        return fallback
    # Strip trailing site slogans like "Suno | AI Music" -> "Suno"
    for sep in (' — ', ' – ', ' | ', ' - ', ' · ', ': '):
        if sep in title:
            left = title.split(sep, 1)[0].strip()
            if 2 <= len(left) <= 32:
                title = left
                break
    if len(title) > 36:
        title = title[:35].rstrip() + '…'
    return title or fallback


def chromium_wayland_app_id(url):
    """Derive the app_id Chromium emits on Wayland for --app=<url>."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or '').lower()
    if parsed.port:
        host = f'{host}_{parsed.port}'
    path = parsed.path or '/'
    if path == '/':
        path_part = '__'
    else:
        path_part = '_' + re.sub(r'[^a-zA-Z0-9._-]+', '_', path.strip('/')) + '_'
    return f'chrome-{host}{path_part}-Default'


def compute_match_tokens(url, desktop_stem, crx_id=None):
    """Compute exact Wayland + X11 window/dock match tokens for a webapp."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or '').lower()
    bare_host = host[4:] if host.startswith('www.') else host

    tokens = []

    def add(tok):
        t = (tok or '').strip().lower()
        if len(t) >= 4 and t not in tokens:
            tokens.append(t)

    add(desktop_stem)
    if crx_id:
        add(crx_id)
        add(f'chrome-{crx_id}-Default')
    add(chromium_wayland_app_id(url))
    if bare_host:
        add(f'chrome-{bare_host}')
        add(f'chrome-www.{bare_host}')
    if host and host != bare_host:
        add(f'chrome-{host}')
    return tokens


def find_chrome_beta_crx(url, profile_dir=CHROME_BETA_PROFILE):
    """Scan Chrome Beta's profile for an installed PWA CRX ID matching url's origin."""
    parsed = urllib.parse.urlsplit(url)
    target_host = (parsed.hostname or '').lower()
    if not target_host:
        return None
    target_bare = target_host[4:] if target_host.startswith('www.') else target_host

    def host_matches(candidate_url):
        if not candidate_url or not isinstance(candidate_url, str):
            return False
        ch = (urllib.parse.urlsplit(candidate_url).hostname or '').lower()
        if not ch:
            return False
        cb = ch[4:] if ch.startswith('www.') else ch
        return cb == target_bare

    # 1. Inspect Chrome Beta Preferences -> web_apps / extensions.settings
    prefs_path = os.path.join(profile_dir, 'Preferences')
    if os.path.isfile(prefs_path):
        try:
            with open(prefs_path, 'r', encoding='utf-8', errors='replace') as fh:
                prefs = json.load(fh)
            ext_settings = prefs.get('extensions', {}).get('settings', {})
            for crx_id, info in ext_settings.items():
                if not re.fullmatch(r'[a-p]{32}', str(crx_id)):
                    continue
                if not isinstance(info, dict):
                    continue
                manifest = info.get('manifest', {})
                if not isinstance(manifest, dict):
                    continue
                app_launch = manifest.get('app', {}).get('launch', {}).get('web_url')
                if host_matches(app_launch) or host_matches(manifest.get('start_url')):
                    return crx_id
        except Exception:
            pass

    # 2. Inspect Extensions/<crx_id>/*/manifest.json
    ext_root = os.path.join(profile_dir, 'Extensions')
    if os.path.isdir(ext_root):
        try:
            for crx_id in os.listdir(ext_root):
                if not re.fullmatch(r'[a-p]{32}', crx_id):
                    continue
                crx_dir = os.path.join(ext_root, crx_id)
                if not os.path.isdir(crx_dir):
                    continue
                for ver in os.listdir(crx_dir):
                    mpath = os.path.join(crx_dir, ver, 'manifest.json')
                    if not os.path.isfile(mpath):
                        continue
                    try:
                        with open(mpath, 'r', encoding='utf-8', errors='replace') as fh:
                            manifest = json.load(fh)
                        app_launch = manifest.get('app', {}).get('launch', {}).get('web_url')
                        if host_matches(app_launch) or host_matches(manifest.get('start_url')):
                            return crx_id
                    except Exception:
                        continue
        except Exception:
            pass

    # 3. Inspect ~/.local/share/applications/chrome-*-Default.desktop for a matching Chrome Beta PWA
    domain_stem = target_bare.split('.')[0] if target_bare else ''
    if os.path.isdir(APPS_DIR):
        try:
            for fname in os.listdir(APPS_DIR):
                m = re.fullmatch(r'chrome-([a-p]{32})-Default\.desktop', fname)
                if not m:
                    continue
                crx_id = m.group(1)
                if not (
                    os.path.isdir(os.path.join(profile_dir, 'Web Applications', 'Manifest Resources', crx_id))
                    or os.path.isdir(os.path.join(profile_dir, 'Web Applications', f'_crx_{crx_id}'))
                    or os.path.isdir(os.path.join(profile_dir, 'Extensions', crx_id))
                ):
                    continue
                fpath = os.path.join(APPS_DIR, fname)
                try:
                    raw = open(fpath, 'r', encoding='utf-8', errors='replace').read()
                    low = raw.lower()
                    if 'google-chrome-beta' not in low:
                        continue
                    if target_bare in low:
                        return crx_id
                    nm = re.search(r'^Name=(.+)$', raw, re.MULTILINE)
                    if nm and domain_stem and len(domain_stem) >= 3:
                        words = re.findall(r'[a-z0-9]+', nm.group(1).lower())
                        if domain_stem in words:
                            return crx_id
                except Exception:
                    continue
        except Exception:
            pass

    return None


class _MetaHTMLParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title_parts = []
        self.og_site_name = ''
        self.app_name = ''
        self.manifest_href = ''
        self.icons = []  # list of (priority, size_hint, href)
        self.has_password_input = False
        self.has_signin_link = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        amap = {k.lower(): (v or '') for k, v in attrs}
        if t == 'title':
            self.in_title = True
        elif t == 'meta':
            prop = amap.get('property', '').lower()
            name = amap.get('name', '').lower()
            content = amap.get('content', '').strip()
            if prop == 'og:site_name' and content and not self.og_site_name:
                self.og_site_name = content
            elif name == 'application-name' and content and not self.app_name:
                self.app_name = content
        elif t == 'link':
            rel = amap.get('rel', '').lower()
            href = amap.get('href', '').strip()
            if not href:
                return
            rels = set(rel.split())
            if 'manifest' in rels and not self.manifest_href:
                self.manifest_href = href
            elif 'apple-touch-icon' in rels or 'apple-touch-icon-precomposed' in rels:
                self.icons.append((3, _parse_icon_size(amap.get('sizes', '')), href))
            elif 'icon' in rels:
                self.icons.append((2, _parse_icon_size(amap.get('sizes', '')), href))
        elif t == 'input':
            if amap.get('type', '').lower() == 'password':
                self.has_password_input = True
        elif t == 'a':
            href = amap.get('href', '')
            if href and LOGIN_PATH_RE.search(href):
                self.has_signin_link = True

    def handle_endtag(self, tag):
        if tag.lower() == 'title':
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)


def _parse_icon_size(sizes_str):
    best = 0
    for m in re.finditer(r'(\d+)x(\d+)', str(sizes_str or '')):
        best = max(best, int(m.group(1)), int(m.group(2)))
    return best


def parse_html_metadata(html_text, base_url):
    """Extract app name, manifest URL, candidate icon URLs, and login hint from HTML."""
    parser = _MetaHTMLParser()
    try:
        parser.feed(html_text[:131072])
    except Exception:
        pass
    fallback = default_name_from_url(base_url)
    raw_title = ''.join(parser.title_parts).strip()
    name = (
        parser.app_name
        or parser.og_site_name
        or clean_title_name(raw_title, fallback)
        or fallback
    )
    manifest_url = urllib.parse.urljoin(base_url, parser.manifest_href) if parser.manifest_href else ''
    icon_urls = []
    for _prio, _sz, href in sorted(parser.icons, key=lambda x: (x[0], x[1]), reverse=True):
        resolved = urllib.parse.urljoin(base_url, href)
        if resolved not in icon_urls:
            icon_urls.append(resolved)
    origin_favicon = urllib.parse.urljoin(base_url, '/favicon.ico')
    if origin_favicon not in icon_urls:
        icon_urls.append(origin_favicon)
    return {
        'name': name,
        'manifest_url': manifest_url,
        'icon_urls': icon_urls,
        'has_account_hint': bool(
            parser.has_password_input
            or parser.has_signin_link
            or LOGIN_PATH_RE.search(base_url)
        ),
    }


def _detect_image_ext(data):
    if not data or len(data) < 4:
        return None
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith(b'\x00\x00\x01\x00'):
        return '.ico'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return '.webp'
    head = data[:256].lstrip().lower()
    if head.startswith(b'<svg') or (head.startswith(b'<?xml') and b'<svg' in data[:512].lower()):
        return '.svg'
    return None


def _http_fetch(url, timeout=6, max_bytes=262144):
    scheme = (urllib.parse.urlsplit(str(url or '')).scheme or '').lower()
    if scheme not in ('http', 'https'):
        raise ValueError(f'Unsupported fetch scheme: {scheme}')
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        ctype = resp.headers.get('Content-Type', '')
        data = resp.read(max_bytes)
        return final_url, ctype, data


def webapp_slot_profile_dir(ws_num):
    data_home = os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share'))
    return os.path.join(data_home, 'j-os', 'webapp-profiles', f'ws{ws_num}')


def find_slot_crx(url, ws_num):
    slot_default = os.path.join(webapp_slot_profile_dir(ws_num), 'Default')
    return find_chrome_beta_crx(url, profile_dir=slot_default) or find_chrome_beta_crx(url)


def probe_site(url, ws_num):
    """Fetch metadata & best icon for a URL. Never raises; returns a dict."""
    fallback_name = default_name_from_url(url)
    result = {
        'url': url,
        'final_url': url,
        'name': fallback_name,
        'icon_path': '',
        'crx_id': find_slot_crx(url, ws_num),
        'has_account_hint': bool(LOGIN_PATH_RE.search(url)),
        'reachable': False,
        'note': '',
    }

    icon_candidates = []
    try:
        final_url, ctype, body = _http_fetch(url, timeout=6, max_bytes=262144)
        result['final_url'] = final_url
        result['reachable'] = True
        if LOGIN_PATH_RE.search(final_url):
            result['has_account_hint'] = True

        if 'html' in ctype.lower() or b'<html' in body[:1024].lower() or b'<head' in body[:1024].lower():
            meta = parse_html_metadata(body.decode('utf-8', errors='replace'), final_url)
            result['name'] = meta['name'] or fallback_name
            if meta['has_account_hint']:
                result['has_account_hint'] = True
            icon_candidates.extend(meta['icon_urls'])

            if meta['manifest_url']:
                try:
                    _murl, _mtype, mbody = _http_fetch(meta['manifest_url'], timeout=4, max_bytes=65536)
                    mjson = json.loads(mbody.decode('utf-8', errors='replace'))
                    mname = (mjson.get('short_name') or mjson.get('name') or '').strip()
                    if mname and len(mname) <= 36:
                        result['name'] = mname
                    micons = mjson.get('icons', [])
                    if isinstance(micons, list):
                        ranked = []
                        for ic in micons:
                            if isinstance(ic, dict) and ic.get('src'):
                                sz = _parse_icon_size(ic.get('sizes', ''))
                                ranked.append((sz, urllib.parse.urljoin(meta['manifest_url'], ic['src'])))
                        for _sz, iurl in sorted(ranked, key=lambda x: x[0], reverse=True):
                            if iurl not in icon_candidates:
                                icon_candidates.insert(0, iurl)
                except Exception:
                    pass
    except Exception as exc:
        result['note'] = f'Could not reach site directly ({exc.__class__.__name__}); using domain name.'
        icon_candidates.append(urllib.parse.urljoin(url, '/favicon.ico'))

    # Download best valid icon into user icon theme dir
    os.makedirs(ICONS_DIR, exist_ok=True)
    # Remove stale icons for this workspace slot first
    for ext in ('.png', '.svg', '.jpg', '.ico', '.webp'):
        old = os.path.join(ICONS_DIR, f'jos-webapp-ws{ws_num}{ext}')
        if os.path.exists(old):
            try:
                os.remove(old)
            except OSError:
                pass

    for iurl in icon_candidates[:6]:
        if iurl.startswith('data:'):
            continue
        try:
            _iu, _ict, ibytes = _http_fetch(iurl, timeout=4, max_bytes=524288)
            ext = _detect_image_ext(ibytes)
            if ext:
                dest = os.path.join(ICONS_DIR, f'jos-webapp-ws{ws_num}{ext}')
                with open(dest, 'wb') as fh:
                    fh.write(ibytes)
                result['icon_path'] = dest
                break
        except Exception:
            continue

    return result


def create_webapp_desktop(ws_num, url, app_name, icon_path='', crx_id=None, apps_dir=APPS_DIR):
    """Create ~/.local/share/applications/jos-webapp-ws{N}.desktop and return metadata."""
    os.makedirs(apps_dir, exist_ok=True)
    desktop_stem = f'jos-webapp-ws{ws_num}'
    desktop_id = f'{desktop_stem}.desktop'
    desktop_path = os.path.join(apps_dir, desktop_id)

    # Re-check slot / Chrome Beta CRX ID right before creation in case user installed PWA during sign-in
    if crx_id is None:
        crx_id = find_slot_crx(url, ws_num)

    # j-os-webapp always launches with --class=jos-webapp-ws{N}, so StartupWMClass must match it
    wm_class = desktop_stem
    tokens = compute_match_tokens(url, desktop_stem, crx_id)

    clean_name = re.sub(r'[\r\n]+', ' ', (app_name or default_name_from_url(url))).strip()
    if clean_name and len(clean_name) >= 3:
        t_tok = f"title:{clean_name.lower().replace(',', ' ').strip()}"
        if t_tok not in tokens:
            tokens.append(t_tok)
    icon_val = icon_path if (icon_path and os.path.isfile(icon_path)) else 'web-browser'

    quoted_url = _desktop_quote(url)
    exec_cmd = f'/usr/bin/j-os-webapp {ws_num} {quoted_url}'
    if crx_id:
        exec_cmd += f' {crx_id}'

    content = (
        '[Desktop Entry]\n'
        'Version=1.0\n'
        'Type=Application\n'
        'Terminal=false\n'
        f'Name={clean_name}\n'
        f'Comment=J_OS Workspace {ws_num} pinned desktop webapp ({url})\n'
        f'Exec={exec_cmd}\n'
        f'Icon={icon_val}\n'
        f'StartupWMClass={wm_class}\n'
        'Categories=Network;WebBrowser;\n'
        'NoDisplay=false\n'
    )
    with open(desktop_path, 'w', encoding='utf-8') as fh:
        fh.write(content)
    os.chmod(desktop_path, 0o644)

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

    return {
        'desktop_id': desktop_id,
        'desktop_stem': desktop_stem,
        'desktop_path': desktop_path,
        'wm_class': wm_class,
        'crx_id': crx_id or '',
        'match_csv': ','.join(tokens),
        'name': clean_name,
        'url': url,
        'icon': icon_val,
    }


def _desktop_quote(arg):
    # FreeDesktop Exec= spec requires escaping '%' as '%%' so URL percent-encoding isn't corrupted
    s = str(arg or '').replace('%', '%%')
    if re.search(r'[\s"\'\\$`<>~|&;()*?#]', s):
        escaped = s.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$').replace('`', '\\`')
        return f'"{escaped}"'
    return s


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


def remove_from_dock_favorites(desktop_ids):
    """Ensure attached desktop webapps are never pinned as Ubuntu Dock favorites."""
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


def apply_workspace_setting(settings, ws_num, meta):
    """Attach (or clear when meta is None) a workspace webapp in GSettings atomically."""
    prefix = 'center-app' if ws_num == 1 else 'workspace2-app'
    settings.delay()
    try:
        if meta is None:
            settings.set_string(f'{prefix}-id', '')
            settings.set_string(f'{prefix}-url', '')
            settings.set_string(f'{prefix}-match', '')
            return

        hide_ids = [meta['desktop_id']]
        if meta.get('crx_id'):
            hide_ids.append(f"chrome-{meta['crx_id']}-Default.desktop")
        remove_from_dock_favorites(hide_ids)

        settings.set_string(f'{prefix}-url', meta['url'])
        settings.set_string(f'{prefix}-match', meta['match_csv'])
        settings.set_string(f'{prefix}-id', meta['desktop_stem'])
    finally:
        settings.apply()


def mark_onboarded():
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(ONBOARD_MARKER, 'w', encoding='utf-8') as fh:
        fh.write(datetime.datetime.now().astimezone().isoformat() + '\n')


def should_auto_run(settings, marker_path=ONBOARD_MARKER):
    """Return True only on a fresh unconfigured desktop that hasn't run onboarding."""
    if os.path.exists(marker_path):
        return False
    for key in ('center-app-id', 'center-app-url', 'workspace2-app-id', 'workspace2-app-url'):
        try:
            if settings.get_string(key).strip():
                return False
        except Exception:
            pass
    return True


def launch_detached(cmd):
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# ---------------------------------------------------------------------------
# GTK4 / Libadwaita GUI Application
# ---------------------------------------------------------------------------

def run_gui():
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Gdk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    CSS = b"""
    window.jos-onboard {
        background-color: #07131d;
    }
    .jos-hero-card {
        background-color: rgba(10, 28, 42, 0.92);
        border: 1px solid rgba(85, 230, 255, 0.28);
        border-radius: 14px;
        padding: 18px;
    }
    .jos-badge {
        color: #55e6ff;
        font-weight: 700;
        font-size: 11px;
        letter-spacing: 1.5px;
    }
    .jos-heading {
        font-size: 21px;
        font-weight: 700;
        color: #e7fbff;
    }
    .jos-body {
        color: #b8dce6;
        font-size: 13.5px;
    }
    .jos-status-ok {
        color: #5ef2a8;
        font-weight: 600;
    }
    .jos-status-warn {
        color: #ffd166;
        font-weight: 600;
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

    class OnboardApp(Adw.Application):
        def __init__(self, settings):
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
            self.settings = settings
            self.win = None
            self.toast_overlay = None
            self.stack = None
            self.step_pill = None

            self.ws_queue = []      # list of (ws_num, url) to set up on step 4
            self.ws_queue_idx = 0
            self.ws_current_probe = None
            self.ws_results = {}    # ws_num -> meta dict or None

        def do_activate(self):
            if self.win:
                self.win.present()
                return

            Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

            self.win = Adw.ApplicationWindow(
                application=self,
                title='J_OS Desktop Setup Wizard',
                default_width=640,
                default_height=560,
            )
            self.win.add_css_class('jos-onboard')

            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_title_widget(Adw.WindowTitle(
                title='J_OS Desktop Setup',
                subtitle='Browser & Webapp Onboarding',
            ))
            self.step_pill = Gtk.Label(label='STEP 1 OF 5')
            self.step_pill.add_css_class('jos-step-pill')
            header.pack_end(self.step_pill)
            toolbar.add_top_bar(header)

            self.stack = Gtk.Stack(
                transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
                transition_duration=220,
            )
            self.stack.add_named(self._build_chrome_page(), 'chrome')
            self.stack.add_named(self._build_chrome_beta_page(), 'chrome-beta')
            self.stack.add_named(self._build_urls_page(), 'urls')
            self.stack.add_named(self._build_setup_page(), 'setup')
            self.stack.add_named(self._build_done_page(), 'done')

            self.toast_overlay = Adw.ToastOverlay()
            self.toast_overlay.set_child(self.stack)
            toolbar.set_content(self.toast_overlay)

            # CRITICAL: Adw.ApplicationWindow uses set_content(), never set_child()
            self.win.set_content(toolbar)
            self.win.present()

        def _toast(self, message):
            if self.toast_overlay:
                toast = Adw.Toast(title=escape_markup(message), timeout=3)
                self.toast_overlay.add_toast(toast)

        def _goto(self, name, step_text):
            self.stack.set_visible_child_name(name)
            self.step_pill.set_text(step_text)

        def _wrap_page(self, inner_box):
            scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            clamp = Adw.Clamp(maximum_size=560, margin_top=20, margin_bottom=20, margin_start=20, margin_end=20)
            clamp.set_child(inner_box)
            scroll.set_child(clamp)
            return scroll

        # --- Page 1: Google Chrome ---
        def _build_chrome_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class('jos-hero-card')

            badge = Gtk.Label(label='BROWSER 1 OF 2  •  EVERYDAY BROWSING', xalign=0)
            badge.add_css_class('jos-badge')
            card.append(badge)

            heading = Gtk.Label(label='Sign in to Google Chrome', xalign=0, wrap=True)
            heading.add_css_class('jos-heading')
            card.append(heading)

            body = Gtk.Label(
                label=(
                    'In J_OS, Google Chrome is your primary browser for everyday web browsing, '
                    'research tabs, bookmarks, passwords, and extensions.\n\n'
                    'Keeping Chrome dedicated to normal browsing keeps your regular tabs and '
                    'history completely separate from your pinned J_OS desktop background webapps.'
                ),
                xalign=0,
                wrap=True,
            )
            body.add_css_class('jos-body')
            card.append(body)
            box.append(card)

            chrome_bin = find_chrome_stable()
            group = Adw.PreferencesGroup(title='Google Chrome Account')
            status_row = Adw.ActionRow(
                title='Google Chrome',
                subtitle=(
                    escape_markup(f'Detected at {chrome_bin}')
                    if chrome_bin
                    else 'Not installed yet — you can skip this step and sign in later'
                ),
            )
            open_btn = Gtk.Button(label='Open Chrome to Sign In', valign=Gtk.Align.CENTER)
            open_btn.add_css_class('suggested-action')
            open_btn.set_sensitive(bool(chrome_bin))
            open_btn.connect('clicked', lambda _b: self._open_browser_signin(chrome_bin, 'Google Chrome'))
            status_row.add_suffix(open_btn)
            group.add(status_row)
            box.append(group)

            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(12)
            skip_btn = Gtk.Button(label='Skip for Now')
            skip_btn.connect('clicked', lambda _b: self._goto('chrome-beta', 'STEP 2 OF 5'))
            nav.append(skip_btn)

            spacer = Gtk.Box(hexpand=True)
            nav.append(spacer)

            next_btn = Gtk.Button(label='Next: Chrome Beta →')
            next_btn.add_css_class('suggested-action')
            next_btn.connect('clicked', lambda _b: self._goto('chrome-beta', 'STEP 2 OF 5'))
            nav.append(next_btn)
            box.append(nav)

            return self._wrap_page(box)

        # --- Page 2: Google Chrome Beta ---
        def _build_chrome_beta_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class('jos-hero-card')

            badge = Gtk.Label(label='BROWSER 2 OF 2  •  DESKTOP WEBAPP ENGINE', xalign=0)
            badge.add_css_class('jos-badge')
            card.append(badge)

            heading = Gtk.Label(label='Sign in to Google Chrome Beta', xalign=0, wrap=True)
            heading.add_css_class('jos-heading')
            card.append(heading)

            body = Gtk.Label(
                label=(
                    'In J_OS, Google Chrome Beta is reserved exclusively as the isolated runtime '
                    'for your pinned desktop background webapps on Workspace 1 and Workspace 2.\n\n'
                    'Signing into Chrome Beta now lets your desktop webapps sync sessions, '
                    'use Google single sign-on cleanly, and stay completely isolated from your '
                    'regular Chrome windows and Ubuntu Dock icons.'
                ),
                xalign=0,
                wrap=True,
            )
            body.add_css_class('jos-body')
            card.append(body)
            box.append(card)

            beta_bin = find_chrome_beta()
            group = Adw.PreferencesGroup(title='Google Chrome Beta Account')
            status_row = Adw.ActionRow(
                title='Google Chrome Beta',
                subtitle=(
                    escape_markup(f'Detected at {beta_bin}')
                    if beta_bin
                    else 'Not installed yet — webapps will fall back to your available Chromium browser'
                ),
            )
            open_btn = Gtk.Button(label='Open Chrome Beta to Sign In', valign=Gtk.Align.CENTER)
            open_btn.add_css_class('suggested-action')
            open_btn.set_sensitive(bool(beta_bin))
            open_btn.connect('clicked', lambda _b: self._open_browser_signin(beta_bin, 'Google Chrome Beta'))
            status_row.add_suffix(open_btn)
            group.add(status_row)
            box.append(group)

            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(12)
            back_btn = Gtk.Button(label='← Back')
            back_btn.connect('clicked', lambda _b: self._goto('chrome', 'STEP 1 OF 5'))
            nav.append(back_btn)

            spacer = Gtk.Box(hexpand=True)
            nav.append(spacer)

            skip_btn = Gtk.Button(label='Skip')
            skip_btn.connect('clicked', lambda _b: self._goto('urls', 'STEP 3 OF 5'))
            nav.append(skip_btn)

            next_btn = Gtk.Button(label='Next: Choose Webapps →')
            next_btn.add_css_class('suggested-action')
            next_btn.connect('clicked', lambda _b: self._goto('urls', 'STEP 3 OF 5'))
            nav.append(next_btn)
            box.append(nav)

            return self._wrap_page(box)

        def _open_browser_signin(self, binary, label):
            if not binary:
                self._toast(f'{label} is not installed')
                return
            try:
                launch_detached([binary, '--profile-directory=Default', 'https://accounts.google.com/'])
                self._toast(f'Opened {label} — sign in, then return here and click Next')
            except Exception as exc:
                self._toast(f'Could not open {label}: {exc}')

        # --- Page 3: Choose 2 Webapp URLs ---
        def _build_urls_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class('jos-hero-card')

            badge = Gtk.Label(label='DYNAMIC WORKSPACE WEBAPPS', xalign=0)
            badge.add_css_class('jos-badge')
            card.append(badge)

            heading = Gtk.Label(label='Choose Your Two Desktop Webapps', xalign=0, wrap=True)
            heading.add_css_class('jos-heading')
            card.append(heading)

            body = Gtk.Label(
                label=(
                    'Enter the two web addresses you want pinned into the J_OS desktop background. '
                    'Nothing is pre-assigned — J_OS will automatically inspect each site, fetch its '
                    'name and icon, let you sign into its account in Chrome Beta, and attach it.\n\n'
                    'Leave either field blank if you prefer not to attach a webapp to that workspace yet.'
                ),
                xalign=0,
                wrap=True,
            )
            body.add_css_class('jos-body')
            card.append(body)
            box.append(card)

            group = Adw.PreferencesGroup(
                title='Workspace Webapp URLs',
                description='Examples: any AI assistant, music studio, dashboard, calendar, or local web app URL.',
            )
            self.ws1_url_row = Adw.EntryRow(title='Workspace 1 Webapp URL (Home Desktop)')
            self.ws1_url_row.set_text(self.settings.get_string('center-app-url').strip())
            group.add(self.ws1_url_row)

            self.ws2_url_row = Adw.EntryRow(title='Workspace 2 Webapp URL (Second Desktop)')
            self.ws2_url_row.set_text(self.settings.get_string('workspace2-app-url').strip())
            group.add(self.ws2_url_row)
            box.append(group)

            self.url_error_label = Gtk.Label(label='', xalign=0, wrap=True)
            self.url_error_label.add_css_class('jos-status-warn')
            self.url_error_label.set_visible(False)
            box.append(self.url_error_label)

            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(12)
            back_btn = Gtk.Button(label='← Back')
            back_btn.connect('clicked', lambda _b: self._goto('chrome-beta', 'STEP 2 OF 5'))
            nav.append(back_btn)

            spacer = Gtk.Box(hexpand=True)
            nav.append(spacer)

            skip_btn = Gtk.Button(label='Skip Webapps')
            skip_btn.connect('clicked', lambda _b: self._finish_without_webapps())
            nav.append(skip_btn)

            next_btn = Gtk.Button(label='Inspect & Set Up Webapps →')
            next_btn.add_css_class('suggested-action')
            next_btn.connect('clicked', lambda _b: self._begin_webapp_setup())
            nav.append(next_btn)
            box.append(nav)

            return self._wrap_page(box)

        def _finish_without_webapps(self):
            self.ws_results = {}
            self._populate_done_page()
            self._goto('done', 'STEP 5 OF 5')

        def _begin_webapp_setup(self):
            self.url_error_label.set_visible(False)
            raw1 = self.ws1_url_row.get_text().strip()
            raw2 = self.ws2_url_row.get_text().strip()
            try:
                url1 = normalize_url(raw1)
                url2 = normalize_url(raw2)
            except ValueError as err:
                self.url_error_label.set_text(str(err))
                self.url_error_label.set_visible(True)
                return

            self.ws_queue = []
            self.ws_results = {}
            if url1:
                self.ws_queue.append((1, url1))
            elif self.settings.get_string('center-app-url').strip():
                # User explicitly cleared previously configured URL
                apply_workspace_setting(self.settings, 1, None)

            if url2:
                self.ws_queue.append((2, url2))
            elif self.settings.get_string('workspace2-app-url').strip():
                apply_workspace_setting(self.settings, 2, None)

            if not self.ws_queue:
                self._populate_done_page()
                self._goto('done', 'STEP 5 OF 5')
                return

            self.ws_queue_idx = 0
            self._goto('setup', 'STEP 4 OF 5')
            self._load_current_webapp()

        # --- Page 4: Intelligent Discovery, Site Sign-In & Attach ---
        def _build_setup_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class('jos-hero-card')

            header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            self.setup_icon = Gtk.Image.new_from_icon_name('web-browser')
            self.setup_icon.set_pixel_size(56)
            header_row.append(self.setup_icon)

            title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self.setup_badge = Gtk.Label(label='WORKSPACE 1 WEBAPP', xalign=0)
            self.setup_badge.add_css_class('jos-badge')
            title_col.append(self.setup_badge)

            self.setup_heading = Gtk.Label(label='Inspecting site…', xalign=0, wrap=True)
            self.setup_heading.add_css_class('jos-heading')
            title_col.append(self.setup_heading)

            self.setup_url_lbl = Gtk.Label(label='', xalign=0, wrap=True)
            self.setup_url_lbl.add_css_class('jos-body')
            title_col.append(self.setup_url_lbl)
            header_row.append(title_col)
            card.append(header_row)

            self.setup_spinner_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            self.setup_spinner = Gtk.Spinner()
            self.setup_spinner_row.append(self.setup_spinner)
            self.setup_probe_lbl = Gtk.Label(label='Checking site metadata, manifest, and icon…', xalign=0, wrap=True)
            self.setup_probe_lbl.add_css_class('jos-body')
            self.setup_spinner_row.append(self.setup_probe_lbl)
            card.append(self.setup_spinner_row)

            box.append(card)

            # App details group
            details = Adw.PreferencesGroup(title='Detected Webapp Details')
            self.setup_name_row = Adw.EntryRow(title='App Name')
            details.add(self.setup_name_row)

            self.setup_detect_row = Adw.ActionRow(
                title='Runtime &amp; Window Matching',
                subtitle='Scanning Chrome Beta profile…',
            )
            details.add(self.setup_detect_row)
            box.append(details)

            # Site account sign-in group
            signin_group = Adw.PreferencesGroup(
                title='Step A — Sign In to This Site (If It Uses an Account)',
                description=(
                    'Open the site in Chrome Beta first so you can sign into your account '
                    '(or install it as a Chrome Beta app). Once signed in, attach it below.'
                ),
            )
            self.setup_signin_row = Adw.ActionRow(
                title='Open in Chrome Beta',
                subtitle='Opens inside the dedicated Chrome Beta webapp profile',
            )
            self.setup_signin_btn = Gtk.Button(label='Open Site to Sign In', valign=Gtk.Align.CENTER)
            self.setup_signin_btn.connect('clicked', lambda _b: self._open_current_site_for_signin())
            self.setup_signin_row.add_suffix(self.setup_signin_btn)
            signin_group.add(self.setup_signin_row)
            box.append(signin_group)

            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(10)
            back_btn = Gtk.Button(label='← Edit URLs')
            back_btn.connect('clicked', lambda _b: self._goto('urls', 'STEP 3 OF 5'))
            nav.append(back_btn)

            spacer = Gtk.Box(hexpand=True)
            nav.append(spacer)

            skip_one_btn = Gtk.Button(label='Skip This Workspace')
            skip_one_btn.connect('clicked', lambda _b: self._advance_setup_queue())
            nav.append(skip_one_btn)

            self.attach_btn = Gtk.Button(label='Create & Attach to Workspace 1')
            self.attach_btn.add_css_class('suggested-action')
            self.attach_btn.connect('clicked', lambda _b: self._attach_current_webapp())
            nav.append(self.attach_btn)
            box.append(nav)

            return self._wrap_page(box)

        def _load_current_webapp(self):
            ws_num, url = self.ws_queue[self.ws_queue_idx]
            total = len(self.ws_queue)
            self.ws_current_probe = {
                'ws_num': ws_num,
                'url': url,
                'name': default_name_from_url(url),
                'icon_path': '',
                'crx_id': None,
            }

            self.setup_badge.set_text(f'WORKSPACE {ws_num} WEBAPP  •  {self.ws_queue_idx + 1} OF {total}')
            self.setup_heading.set_text(f'Setting up Workspace {ws_num}')
            self.setup_url_lbl.set_text(url)
            self.setup_icon.set_from_icon_name('web-browser')
            self.setup_name_row.set_text(default_name_from_url(url))
            self.setup_detect_row.set_subtitle('Inspecting site and scanning Chrome Beta profile…')
            self.setup_signin_row.set_subtitle('Opens inside the dedicated Chrome Beta webapp profile')
            self.attach_btn.set_label(f'Create & Attach to Workspace {ws_num}')
            self.attach_btn.set_sensitive(False)
            self.setup_spinner_row.set_visible(True)
            self.setup_spinner.start()
            self.setup_probe_lbl.set_text('Fetching site metadata, manifest, and icon…')

            token = (self.ws_queue_idx, ws_num, url)

            def worker():
                info = probe_site(url, ws_num)
                GLib.idle_add(self._on_probe_complete, token, info)

            threading.Thread(target=worker, daemon=True).start()

        def _on_probe_complete(self, token, info):
            if self.ws_queue_idx >= len(self.ws_queue):
                return False
            ws_num, url = self.ws_queue[self.ws_queue_idx]
            if token != (self.ws_queue_idx, ws_num, url):
                return False

            info['ws_num'] = ws_num
            self.ws_current_probe = info

            self.setup_spinner.stop()
            self.setup_spinner_row.set_visible(False)
            self.setup_heading.set_text(info['name'])
            self.setup_name_row.set_text(info['name'])

            if info.get('icon_path') and os.path.isfile(info['icon_path']):
                try:
                    self.setup_icon.set_from_file(info['icon_path'])
                except Exception:
                    self.setup_icon.set_from_icon_name('web-browser')

            if info.get('crx_id'):
                detect_msg = f"Existing Chrome Beta PWA detected ({info['crx_id'][:10]}…) — will launch natively"
            else:
                detect_msg = f"Dynamic Chrome Beta app mode ({chromium_wayland_app_id(url)})"
            if info.get('note'):
                detect_msg += f"  •  {info['note']}"
            self.setup_detect_row.set_subtitle(escape_markup(detect_msg))

            if info.get('has_account_hint'):
                self.setup_signin_row.set_subtitle(
                    'Account sign-in detected — click Open Site to Sign In before attaching'
                )
            else:
                self.setup_signin_row.set_subtitle(
                    'Optional: open in Chrome Beta to sign in if this site uses an account'
                )

            self.attach_btn.set_sensitive(True)
            return False

        def _open_current_site_for_signin(self):
            if not self.ws_current_probe:
                return
            ws_num = self.ws_current_probe['ws_num']
            url = self.ws_current_probe['url']
            browser = find_webapp_browser()
            if not browser:
                self._toast('No Chromium/Chrome browser found')
                return
            try:
                # Open directly in the isolated per-slot profile used by j-os-webapp,
                # seeding from Step 2's Chrome Beta profile first if not yet initialized.
                profile_dir = webapp_slot_profile_dir(ws_num)
                src_profile = os.path.expanduser('~/.config/google-chrome-beta')
                seed_marker = os.path.join(profile_dir, '.jos-seeded')
                if not os.path.isfile(seed_marker) and os.path.isdir(src_profile) and not os.path.isdir(os.path.join(profile_dir, 'Default')):
                    os.makedirs(profile_dir, exist_ok=True)
                    skip_names = {
                        'SingletonLock', 'SingletonCookie', 'SingletonSocket', 'DevToolsActivePort',
                        'LOCK', 'Cache', 'Code Cache', 'GPUCache', 'GrShaderCache', 'GraphiteDawnCache',
                        'ShaderCache', 'DawnWebGPUCache', 'DawnGraphiteCache', 'Crash Reports',
                        'BrowserMetrics', 'component_crx_cache', 'extensions_crx_cache',
                        'OptimizationGuidePredictionModels', 'OnDeviceHeadSuggestModel',
                        'Safe Browsing', 'WidevineCdm', 'CacheStorage',
                    }
                    for top in ('Local State', 'Default'):
                        sp = os.path.join(src_profile, top)
                        dp = os.path.join(profile_dir, top)
                        if os.path.isdir(sp):
                            shutil.copytree(
                                sp, dp, symlinks=False, dirs_exist_ok=True,
                                ignore=lambda _d, names: [n for n in names if n in skip_names or n.startswith('Singleton') or n.endswith(('-journal', '-wal', '-shm'))],
                            )
                        elif os.path.isfile(sp):
                            try:
                                shutil.copy2(sp, dp)
                            except OSError:
                                pass
                    try:
                        with open(seed_marker, 'w', encoding='utf-8') as fh:
                            fh.write('seeded-by-onboard\n')
                    except OSError:
                        pass
                else:
                    os.makedirs(profile_dir, exist_ok=True)
                launch_detached([
                    browser,
                    f'--user-data-dir={profile_dir}',
                    '--profile-directory=Default',
                    '--no-first-run',
                    '--no-default-browser-check',
                    url,
                ])
                self._toast('Opened site in Chrome Beta — sign in, then click Create & Attach')
            except Exception as exc:
                self._toast(f'Could not launch browser: {exc}')

        def _attach_current_webapp(self):
            if not self.ws_current_probe:
                return
            ws_num = self.ws_current_probe['ws_num']
            url = self.ws_current_probe['url']
            app_name = self.setup_name_row.get_text().strip() or self.ws_current_probe['name']
            icon_path = self.ws_current_probe.get('icon_path', '')

            try:
                # Re-scan isolated slot / Chrome Beta profile in case user installed PWA during sign-in
                crx_id = find_slot_crx(url, ws_num)
                meta = create_webapp_desktop(
                    ws_num=ws_num,
                    url=url,
                    app_name=app_name,
                    icon_path=icon_path,
                    crx_id=crx_id,
                )
                apply_workspace_setting(self.settings, ws_num, meta)
                self.ws_results[ws_num] = meta
                self._toast(f"Attached {meta['name']} to Workspace {ws_num}")
                self._advance_setup_queue()
            except Exception as exc:
                self._toast(f'Failed to attach Workspace {ws_num} webapp: {exc}')

        def _advance_setup_queue(self):
            self.ws_queue_idx += 1
            if self.ws_queue_idx < len(self.ws_queue):
                self._load_current_webapp()
            else:
                self._populate_done_page()
                self._goto('done', 'STEP 5 OF 5')

        # --- Page 5: Done ---
        def _build_done_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class('jos-hero-card')

            badge = Gtk.Label(label='SETUP COMPLETE', xalign=0)
            badge.add_css_class('jos-badge')
            card.append(badge)

            heading = Gtk.Label(label='Your J_OS Desktop Is Ready', xalign=0, wrap=True)
            heading.add_css_class('jos-heading')
            card.append(heading)

            body = Gtk.Label(
                label=(
                    'Your selected webapps are now attached to the J_OS desktop surface and '
                    'hidden from the Ubuntu Dock. You can re-run this wizard anytime from the '
                    'bottom-right Gear menu → Webapp Setup Wizard.'
                ),
                xalign=0,
                wrap=True,
            )
            body.add_css_class('jos-body')
            card.append(body)
            box.append(card)

            group = Adw.PreferencesGroup(title='Attached Desktop Webapps')
            self.done_ws1_row = Adw.ActionRow(title='Workspace 1 Webapp', subtitle='Not configured')
            self.done_ws2_row = Adw.ActionRow(title='Workspace 2 Webapp', subtitle='Not configured')
            group.add(self.done_ws1_row)
            group.add(self.done_ws2_row)
            box.append(group)

            nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            nav.set_margin_top(12)
            rerun_btn = Gtk.Button(label='← Change Webapps')
            rerun_btn.connect('clicked', lambda _b: self._goto('urls', 'STEP 3 OF 5'))
            nav.append(rerun_btn)

            spacer = Gtk.Box(hexpand=True)
            nav.append(spacer)

            finish_btn = Gtk.Button(label='Finish')
            finish_btn.add_css_class('suggested-action')
            finish_btn.connect('clicked', lambda _b: self._on_finish())
            nav.append(finish_btn)
            box.append(nav)

            return self._wrap_page(box)

        def _populate_done_page(self):
            mark_onboarded()
            for ws_num, row, id_key, url_key in (
                (1, self.done_ws1_row, 'center-app-id', 'center-app-url'),
                (2, self.done_ws2_row, 'workspace2-app-id', 'workspace2-app-url'),
            ):
                meta = self.ws_results.get(ws_num)
                if meta:
                    row.set_title(escape_markup(f"Workspace {ws_num}: {meta['name']}"))
                    row.set_subtitle(escape_markup(meta['url']))
                else:
                    cur_url = self.settings.get_string(url_key).strip()
                    cur_id = self.settings.get_string(id_key).strip()
                    row.set_title(f'Workspace {ws_num} Webapp')
                    if cur_url or cur_id:
                        row.set_subtitle(escape_markup(cur_url or cur_id))
                    else:
                        row.set_subtitle('Not configured (open Gear Menu → Webapp Setup Wizard anytime)')

        def _on_finish(self):
            mark_onboarded()
            self.quit()

    settings = load_ext_settings()
    app = OnboardApp(settings)
    return app.run(None)


def main(argv=None):
    parser = argparse.ArgumentParser(description='J_OS Desktop Webapp Onboarding Wizard')
    parser.add_argument('--auto', action='store_true', help='Only launch if user has not onboarded yet')
    parser.add_argument('--force', action='store_true', help='Always open the onboarding wizard')
    parser.add_argument('--delay', type=float, default=0.0, help='Optional startup delay in seconds')
    args = parser.parse_args(argv)

    if args.auto and not args.force:
        if os.path.exists(ONBOARD_MARKER):
            return 0
        try:
            settings = load_ext_settings()
            if not should_auto_run(settings):
                mark_onboarded()
                return 0
        except Exception:
            pass

    if args.delay > 0:
        time.sleep(args.delay)

    return run_gui()


if __name__ == '__main__':
    sys.exit(main())
