#!/usr/bin/python3
"""J_OS Security Vault — Unifies DirKrypt (gocryptfs), KryptLock (.krypt), and PassSave.

Security properties:
  - Vault Folders: real FUSE AES-256-GCM encryption via gocryptfs (zero root,
    zero plaintext on disk, passwords piped over stdin only, auto-lock idle timer).
  - File Locker (KryptLock): keeps the .krypt file extension, uses chunked
    streaming AES-256-GCM (JKL2 format, PBKDF2-HMAC-SHA256 600,000 iterations)
    with atomic temp+fsync+replace writes AND full backward compatibility with
    legacy KryptLock.py .krypt and password-protected .key files.
  - PassSave: single encrypted ~/.local/share/j-os/passsave/vault.krypt file,
    decrypted ONLY in RAM, real user master passphrase, zero secret logging,
    20s clipboard auto-clear, 5-minute idle auto-lock, and local GPG key management.
"""

import argparse
import base64
import json
import os
import secrets
import shutil
import string
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jos_theme import escape_markup, install_live_theme, load_jos_settings

KRYPT_EXT = '.krypt'
JKL2_MAGIC = b'JKL2'
JKL2_MODE_PASS = 1
JKL2_MODE_KEY = 2
JKL2_CHUNK = 65536
PBKDF2_ITERS = 600_000
LEGACY_KEY_ITERS = 100_000

VAULT_REGISTRY = os.path.expanduser('~/.config/j-os/vaults.json')
VAULT_CIPHER_BASE = os.path.expanduser('~/.local/share/j-os/vaults')
VAULT_MOUNT_BASE = os.path.expanduser('~/J_OS_Vault')
PASSSAVE_DIR = os.path.expanduser('~/.local/share/j-os/passsave')
PASSSAVE_FILE = os.path.join(PASSSAVE_DIR, f'vault{KRYPT_EXT}')
AUTO_LOCK_SECONDS = 300

RECORD_SCHEMAS = {
    'Online Account': [
        ('Name', False), ('Email', False), ('Username', False),
        ('Password', True), ('Business', False), ('Website', False), ('Notes', False),
    ],
    'Bank Card': [
        ('Name', False), ('Name on Card', False), ('Card Number', True),
        ('Expiration', False), ('Issuer', False), ('CVC', True), ('PIN', True),
    ],
    "Driver's License": [
        ('Name', False), ('Number', True), ('Expiration', False), ('State / Notes', False),
    ],
    'Membership Card': [
        ('Name', False), ('Issuer', False), ('Number', False),
    ],
    'PIN': [
        ('Name', False), ('Category', False), ('PIN', True),
    ],
    'Passcode': [
        ('Name', False), ('Category', False), ('Passcode', True),
    ],
    'SSN': [
        ('Name', False), ('SSN', True),
    ],
    'Contact': [
        ('Name', False), ('Work Phone', False), ('Home Phone', False),
        ('Cell Phone', False), ('Email', False), ('Address', False),
        ('Position', False), ('Company', False),
    ],
    'Secure Note': [
        ('Name', False), ('Note', True),
    ],
}


# ---------------------------------------------------------------------------
# Crypto primitives (JKL2 streaming AES-256-GCM + legacy KryptLock.py compat)
# ---------------------------------------------------------------------------

def derive_aes_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERS) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode('utf-8'))


def save_kryptlock_keyfile(path: str, raw_key: bytes, passphrase: str):
    """Save a 32-byte AES key wrapped with PBKDF2+Fernet (compatible with legacy KryptLock .key)."""
    salt = os.urandom(16)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=LEGACY_KEY_ITERS,
    )
    wrap_key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode('utf-8')))
    wrapped = Fernet(wrap_key).encrypt(raw_key)
    fd, tmp = tempfile.mkstemp(prefix='.jkl-key-', dir=os.path.dirname(os.path.abspath(path)) or '.')
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(salt + wrapped)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_kryptlock_keyfile(path: str, passphrase: str) -> bytes:
    with open(path, 'rb') as fh:
        blob = fh.read()
    if len(blob) < 32:
        raise ValueError('Invalid .key file (too short).')
    salt = blob[:16]
    wrapped = blob[16:]
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=LEGACY_KEY_ITERS,
    )
    wrap_key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode('utf-8')))
    raw = Fernet(wrap_key).decrypt(wrapped)
    if len(raw) not in (16, 24, 32):
        raise ValueError('Unwrapped key has invalid AES key length.')
    return raw


def encrypt_file_krypt(src_path: str, passphrase: str = None, raw_key: bytes = None, remove_source: bool = False) -> str:
    """Encrypt src_path -> src_path + '.krypt' using streaming JKL2 AES-256-GCM."""
    if raw_key is not None:
        mode = JKL2_MODE_KEY
        salt = b'\x00' * 16
        key = raw_key
    elif passphrase:
        mode = JKL2_MODE_PASS
        salt = os.urandom(16)
        key = derive_aes_key(passphrase, salt, PBKDF2_ITERS)
    else:
        raise ValueError('Provide either a passphrase or a loaded .key.')

    dst_path = src_path + KRYPT_EXT
    parent = os.path.dirname(os.path.abspath(dst_path)) or '.'
    aes = AESGCM(key)
    fd, tmp_path = tempfile.mkstemp(prefix='.jkl-enc-', dir=parent)
    try:
        with open(src_path, 'rb') as fin, os.fdopen(fd, 'wb') as fout:
            fout.write(struct.pack('>4sB16sI', JKL2_MAGIC, mode, salt, JKL2_CHUNK))
            idx = 0
            while True:
                chunk = fin.read(JKL2_CHUNK)
                if not chunk:
                    break
                nonce = os.urandom(12)
                aad = struct.pack('>4sQ', JKL2_MAGIC, idx)
                ct = aes.encrypt(nonce, chunk, aad)
                fout.write(struct.pack('>I', len(ct)))
                fout.write(nonce)
                fout.write(ct)
                idx += 1
            fout.write(struct.pack('>I', 0))  # EOF sentinel
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp_path, dst_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    if remove_source and os.path.exists(src_path):
        os.unlink(src_path)
    return dst_path


def decrypt_file_krypt(src_path: str, passphrase: str = None, raw_key: bytes = None, remove_source: bool = False) -> str:
    """Decrypt a .krypt file (JKL2 streaming format OR legacy KryptLock.py AES-GCM format)."""
    if src_path.endswith(KRYPT_EXT):
        dst_path = src_path[:-len(KRYPT_EXT)]
    else:
        dst_path = src_path + '.decrypted'

    parent = os.path.dirname(os.path.abspath(dst_path)) or '.'
    fd, tmp_path = tempfile.mkstemp(prefix='.jkl-dec-', dir=parent)
    try:
        with open(src_path, 'rb') as fin, os.fdopen(fd, 'wb') as fout:
            head = fin.read(4)
            if head == JKL2_MAGIC:
                rest = fin.read(21)
                if len(rest) != 21:
                    raise ValueError('Corrupted JKL2 header.')
                mode, salt, _chunk_sz = struct.unpack('>B16sI', rest)
                if mode == JKL2_MODE_PASS:
                    if not passphrase:
                        raise ValueError('This .krypt file was encrypted with a passphrase — switch to Passphrase Mode.')
                    key = derive_aes_key(passphrase, salt, PBKDF2_ITERS)
                elif mode == JKL2_MODE_KEY:
                    if raw_key is None:
                        raise ValueError('This .krypt file was encrypted with a .key file — load your .key first.')
                    key = raw_key
                else:
                    raise ValueError(f'Unsupported JKL2 mode: {mode}')

                aes = AESGCM(key)
                idx = 0
                saw_eof = False
                while True:
                    len_buf = fin.read(4)
                    if len(len_buf) != 4:
                        raise ValueError('Unexpected EOF (truncated .krypt file).')
                    (ct_len,) = struct.unpack('>I', len_buf)
                    if ct_len == 0:
                        saw_eof = True
                        break
                    nonce = fin.read(12)
                    ct = fin.read(ct_len)
                    if len(nonce) != 12 or len(ct) != ct_len:
                        raise ValueError('Truncated chunk in .krypt file.')
                    aad = struct.pack('>4sQ', JKL2_MAGIC, idx)
                    pt = aes.decrypt(nonce, ct, aad)
                    fout.write(pt)
                    idx += 1
                if not saw_eof:
                    raise ValueError('Missing EOF sentinel.')
            else:
                # Legacy KryptLock.py format: 12-byte nonce + AESGCM ciphertext (raw 256-bit key)
                if raw_key is None:
                    raise ValueError(
                        'Legacy KryptLock .krypt file detected — switch to Keyfile Mode and load the .key used to encrypt it.'
                    )
                blob = head + fin.read()
                if len(blob) < 28:
                    raise ValueError('Invalid legacy .krypt file (too short).')
                nonce = blob[:12]
                ct = blob[12:]
                pt = AESGCM(raw_key).decrypt(nonce, ct, None)
                fout.write(pt)

            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp_path, dst_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    if remove_source and os.path.exists(src_path):
        os.unlink(src_path)
    return dst_path


def encrypt_passsave_bytes(payload: dict, key: bytes, salt: bytes) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    nonce = os.urandom(12)
    aad = b'JPS1' + salt
    ct = AESGCM(key).encrypt(nonce, raw, aad)
    return b'JPS1' + salt + nonce + ct


def decrypt_passsave_bytes(blob: bytes, passphrase: str):
    if len(blob) < 4 + 16 + 12 + 16 or not blob.startswith(b'JPS1'):
        raise ValueError('Invalid PassSave vault file format.')
    salt = blob[4:20]
    nonce = blob[20:32]
    ct = blob[32:]
    key = derive_aes_key(passphrase, salt, PBKDF2_ITERS)
    raw = AESGCM(key).decrypt(nonce, ct, b'JPS1' + salt)
    return json.loads(raw.decode('utf-8')), key, salt


def atomic_write_private(path: str, data: bytes):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.jps-', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def is_mounted(mount_dir: str) -> bool:
    target = os.path.realpath(mount_dir)
    try:
        with open('/proc/mounts', 'r', encoding='utf-8') as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    mnt = parts[1].replace('\\040', ' ')
                    if os.path.realpath(mnt) == target:
                        return True
    except OSError:
        pass
    return False


def find_fusermount():
    return shutil.which('fusermount3') or shutil.which('fusermount')


def generate_strong_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits + '!@#$%^&*()-_=+'
    while True:
        pwd = ''.join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pwd) and any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd) and any(c in '!@#$%^&*()-_=+' for c in pwd)):
            return pwd


def check_passphrase_strength(pwd: str) -> tuple[bool, str]:
    if len(pwd) < 8:
        return False, 'Must be at least 8 characters.'
    classes = sum([
        any(c.islower() for c in pwd),
        any(c.isupper() for c in pwd),
        any(c.isdigit() for c in pwd),
        any(not c.isalnum() for c in pwd),
    ])
    if classes < 3:
        return False, 'Use at least 3 character types (upper, lower, digits, symbols).'
    return True, 'Strong passphrase.'


# ---------------------------------------------------------------------------
# Main Window
# ---------------------------------------------------------------------------

class SecurityVaultWindow(Adw.ApplicationWindow):
    def __init__(self, app, initial_tab='vault'):
        super().__init__(application=app, title='J_OS Security Vault')
        self.set_default_size(940, 720)
        self.add_css_class('jos-app')

        self._settings = load_jos_settings()
        self._theme_provider = install_live_theme(self._settings)

        # KryptLock state
        self._krypt_raw_key = None
        self._krypt_key_label = None
        self._krypt_busy = False

        # PassSave RAM-only state
        self._ps_key = None
        self._ps_salt = None
        self._ps_data = None
        self._ps_last_activity = time.monotonic()
        self._ps_lock_timer = GLib.timeout_add_seconds(15, self._check_passsave_idle)
        self._clip_clear_timer = 0
        self._last_copied_secret = None

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_content(root)

        header = Adw.HeaderBar()
        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self._stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        root.append(header)

        self._stack.add_titled_with_icon(
            self._build_vault_tab(), 'vault', 'Vault Folders (DirKrypt)', 'folder-symbolic'
        )
        self._stack.add_titled_with_icon(
            self._build_kryptlock_tab(), 'kryptlock', f'File Locker ({KRYPT_EXT})', 'security-high-symbolic'
        )
        self._stack.add_titled_with_icon(
            self._build_passsave_tab(), 'passsave', 'PassSave Vault', 'dialog-password-symbolic'
        )
        self._stack.set_vexpand(True)
        root.append(self._stack)

        # Global status bar
        sbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sbar.set_margin_start(14)
        sbar.set_margin_end(14)
        sbar.set_margin_top(6)
        sbar.set_margin_bottom(10)
        self._status_lbl = Gtk.Label(label='Ready. All cryptographic operations stay 100% local.', xalign=0, hexpand=True, ellipsize=3)
        self._status_lbl.add_css_class('jos-muted')
        sbar.append(self._status_lbl)
        root.append(sbar)

        if initial_tab in ('vault', 'kryptlock', 'passsave'):
            self._stack.set_visible_child_name(initial_tab)

        self.connect('close-request', self._on_close)

    def _on_close(self, *_args):
        if self._ps_lock_timer:
            GLib.source_remove(self._ps_lock_timer)
            self._ps_lock_timer = 0
        if self._clip_clear_timer:
            GLib.source_remove(self._clip_clear_timer)
            self._clip_clear_timer = 0
        self._lock_passsave(silent=True)
        return False

    def _set_status(self, msg: str, severity: str = 'muted'):
        for c in ('jos-muted', 'jos-sev-ok', 'jos-sev-err', 'jos-sev-warn'):
            self._status_lbl.remove_css_class(c)
        cls = {'ok': 'jos-sev-ok', 'err': 'jos-sev-err', 'warn': 'jos-sev-warn'}.get(severity, 'jos-muted')
        self._status_lbl.add_css_class(cls)
        self._status_lbl.set_text(msg)

    # =======================================================================
    # TAB 1: Vault Folders (DirKrypt powered by gocryptfs)
    # =======================================================================

    def _load_vault_registry(self) -> list:
        try:
            with open(VAULT_REGISTRY, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return []

    def _save_vault_registry(self, items: list):
        atomic_write_private(VAULT_REGISTRY, json.dumps(items, indent=2).encode('utf-8'))

    def _build_vault_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(6)

        has_gocrypt = bool(shutil.which('gocryptfs')) and bool(find_fusermount())

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        top.add_css_class('jos-panel')
        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        t = Gtk.Label(label='ENCRYPTED VAULT FOLDERS (DirKrypt · gocryptfs FUSE AES-256-GCM)', xalign=0)
        t.add_css_class('jos-title')
        info_col.append(t)
        if has_gocrypt:
            sub = Gtk.Label(
                label='Zero root required. Plaintext never touches disk — folders mount on demand in Files (Nautilus) and auto-lock on idle.',
                xalign=0, wrap=True,
            )
            sub.add_css_class('jos-muted')
        else:
            sub = Gtk.Label(
                label='gocryptfs is not installed yet. Run `sudo apt install gocryptfs` (included in J_OS Recommends) then click Refresh.',
                xalign=0, wrap=True,
            )
            sub.add_css_class('jos-sev-warn')
        info_col.append(sub)
        top.append(info_col)

        ref_btn = Gtk.Button(label='Refresh')
        ref_btn.connect('clicked', lambda *_: self._refresh_vaults())
        top.append(ref_btn)

        new_btn = Gtk.Button(label='New Vault…')
        new_btn.add_css_class('jos-accent-btn')
        new_btn.set_sensitive(has_gocrypt)
        new_btn.connect('clicked', self._open_new_vault_dialog)
        top.append(new_btn)
        box.append(top)

        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._vault_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scroll.set_child(self._vault_list_box)
        box.append(scroll)

        self._refresh_vaults()
        return box

    def _refresh_vaults(self):
        while (child := self._vault_list_box.get_first_child()) is not None:
            self._vault_list_box.remove(child)

        vaults = self._load_vault_registry()
        if not vaults:
            empty = Gtk.Label(
                label='No encrypted vault folders configured yet. Click "New Vault…" to create your first DirKrypt vault.',
                xalign=0, wrap=True,
            )
            empty.add_css_class('jos-muted')
            empty.set_margin_top(16)
            self._vault_list_box.append(empty)
            return

        has_gocrypt = bool(shutil.which('gocryptfs')) and bool(find_fusermount())
        for v in vaults:
            name = v.get('name', 'Vault')
            cipher = v.get('cipher_dir', '')
            mount = v.get('mount_dir', '')
            idle_m = int(v.get('idle_minutes', 15) or 15)
            mounted = is_mounted(mount) if mount else False

            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            card.add_css_class('jos-panel')

            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            nlbl = Gtk.Label(xalign=0)
            nlbl.set_markup(f'<span weight="bold">{escape_markup(name)}</span>')
            row1.append(nlbl)
            badge = Gtk.Label(label='UNLOCKED' if mounted else 'LOCKED')
            badge.add_css_class('jos-badge')
            badge.add_css_class('jos-sev-ok' if mounted else 'jos-muted')
            row1.append(badge)
            col.append(row1)

            plbl = Gtk.Label(label=f'Mount: {mount}  |  Auto-lock: {idle_m}m', xalign=0, ellipsize=3)
            plbl.add_css_class('jos-muted')
            col.append(plbl)
            clbl = Gtk.Label(label=f'Encrypted store: {cipher}', xalign=0, ellipsize=3)
            clbl.add_css_class('jos-muted')
            col.append(clbl)
            card.append(col)

            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            if mounted:
                open_b = Gtk.Button(label='Open in Files')
                open_b.add_css_class('jos-accent-btn')
                open_b.connect('clicked', lambda _b, m=mount: subprocess.Popen(['nautilus', m]))
                btns.append(open_b)

                lock_b = Gtk.Button(label='Lock')
                lock_b.connect('clicked', lambda _b, item=v: self._lock_vault(item))
                btns.append(lock_b)
            else:
                unlock_b = Gtk.Button(label='Unlock & Open')
                unlock_b.add_css_class('jos-accent-btn')
                unlock_b.set_sensitive(has_gocrypt)
                unlock_b.connect('clicked', lambda _b, item=v: self._unlock_vault_prompt(item))
                btns.append(unlock_b)

            pw_b = Gtk.Button(label='Password')
            pw_b.set_sensitive(has_gocrypt)
            pw_b.connect('clicked', lambda _b, item=v: self._change_vault_password_prompt(item))
            btns.append(pw_b)

            rm_b = Gtk.Button(label='Unlist')
            rm_b.set_tooltip_text('Removes from this list only; encrypted files remain untouched on disk.')
            rm_b.connect('clicked', lambda _b, item=v: self._unlist_vault(item))
            btns.append(rm_b)

            card.append(btns)
            self._vault_list_box.append(card)

    def _open_new_vault_dialog(self, *_args):
        dlg = Adw.Window(transient_for=self, modal=True, title='Create Encrypted Vault Folder')
        dlg.set_default_size(500, 340)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)

        name_e = Gtk.Entry(placeholder_text='e.g. Personal')
        idle_adj = Gtk.Adjustment(value=15, lower=1, upper=240, step_increment=5)
        idle_spin = Gtk.SpinButton(adjustment=idle_adj)
        pw1 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Vault passphrase')
        pw2 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Confirm passphrase')
        err_lbl = Gtk.Label(label='', xalign=0, wrap=True)
        err_lbl.add_css_class('jos-sev-err')

        grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        for row_i, (lbl_t, widget) in enumerate([
            ('Vault Name:', name_e),
            ('Idle Auto-Lock (min):', idle_spin),
            ('Passphrase:', pw1),
            ('Confirm Passphrase:', pw2),
        ]):
            grid.attach(Gtk.Label(label=lbl_t, xalign=0), 0, row_i, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, row_i, 1, 1)
        box.append(grid)
        box.append(err_lbl)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        c_btn = Gtk.Button(label='Cancel')
        c_btn.connect('clicked', lambda *_: dlg.close())
        ok_btn = Gtk.Button(label='Create Vault')
        ok_btn.add_css_class('jos-accent-btn')

        def _create(*_):
            vname = ''.join(ch for ch in name_e.get_text().strip() if ch.isalnum() or ch in ('-', '_', ' ')).strip()
            if not vname:
                err_lbl.set_text('Enter a valid vault name.')
                return
            p1, p2 = pw1.get_text(), pw2.get_text()
            if p1 != p2:
                err_lbl.set_text('Passphrases do not match.')
                return
            strong, why = check_passphrase_strength(p1)
            if not strong:
                err_lbl.set_text(why)
                return

            slug = vname.replace(' ', '_')
            cipher_dir = os.path.join(VAULT_CIPHER_BASE, f'{slug}.cipher')
            mount_dir = os.path.join(VAULT_MOUNT_BASE, slug)
            if os.path.exists(os.path.join(cipher_dir, 'gocryptfs.conf')):
                err_lbl.set_text(f'Vault "{vname}" already exists at {cipher_dir}.')
                return

            os.makedirs(cipher_dir, mode=0o700, exist_ok=True)
            os.makedirs(mount_dir, mode=0o700, exist_ok=True)
            ok_btn.set_sensitive(False)
            idle_min = int(idle_spin.get_value())

            def _worker():
                cp = subprocess.run(
                    ['gocryptfs', '-init', '-q', cipher_dir],
                    input=f'{p1}\n{p1}\n',
                    text=True, capture_output=True, timeout=60,
                )
                if cp.returncode == 0:
                    vaults = self._load_vault_registry()
                    vaults.append({
                        'id': str(uuid.uuid4()),
                        'name': vname,
                        'cipher_dir': cipher_dir,
                        'mount_dir': mount_dir,
                        'idle_minutes': idle_min,
                    })
                    self._save_vault_registry(vaults)
                    GLib.idle_add(lambda: (
                        dlg.close(),
                        self._refresh_vaults(),
                        self._set_status(f'Created encrypted vault "{vname}".', 'ok'),
                    ))
                else:
                    msg = (cp.stderr or cp.stdout or 'gocryptfs -init failed').strip()
                    GLib.idle_add(lambda: (ok_btn.set_sensitive(True), err_lbl.set_text(msg)))

            threading.Thread(target=_worker, daemon=True).start()

        ok_btn.connect('clicked', _create)
        btns.append(c_btn)
        btns.append(ok_btn)
        box.append(btns)
        dlg.present()

    def _unlock_vault_prompt(self, item: dict):
        dlg = Adw.Window(transient_for=self, modal=True, title=f'Unlock Vault: {item["name"]}')
        dlg.set_default_size(420, 180)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)

        pw = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Enter vault passphrase')
        err = Gtk.Label(label='', xalign=0, wrap=True)
        err.add_css_class('jos-sev-err')
        box.append(pw)
        box.append(err)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        ub = Gtk.Button(label='Unlock & Open')
        ub.add_css_class('jos-accent-btn')

        def _do_unlock(*_):
            secret = pw.get_text()
            if not secret:
                err.set_text('Passphrase required.')
                return
            ub.set_sensitive(False)
            os.makedirs(item['mount_dir'], mode=0o700, exist_ok=True)
            idle_m = int(item.get('idle_minutes', 15) or 15)

            def _worker():
                cp = subprocess.run(
                    ['gocryptfs', '-q', '-idle', f'{idle_m}m', item['cipher_dir'], item['mount_dir']],
                    input=f'{secret}\n',
                    text=True, capture_output=True, timeout=30,
                )
                if cp.returncode == 0:
                    subprocess.Popen(['nautilus', item['mount_dir']])
                    GLib.idle_add(lambda: (
                        dlg.close(),
                        self._refresh_vaults(),
                        self._set_status(f'Vault "{item["name"]}" unlocked and opened in Files.', 'ok'),
                    ))
                else:
                    msg = (cp.stderr or cp.stdout or 'Unlock failed (wrong passphrase?).').strip()
                    GLib.idle_add(lambda: (ub.set_sensitive(True), err.set_text(msg)))

            threading.Thread(target=_worker, daemon=True).start()

        pw.connect('activate', _do_unlock)
        ub.connect('clicked', _do_unlock)
        btns.append(cb)
        btns.append(ub)
        box.append(btns)
        dlg.present()

    def _lock_vault(self, item: dict):
        fm = find_fusermount()
        if not fm:
            self._set_status('fusermount3/fusermount not found.', 'err')
            return
        cp = subprocess.run([fm, '-u', item['mount_dir']], capture_output=True, text=True)
        if cp.returncode == 0:
            self._set_status(f'Locked vault "{item["name"]}".', 'ok')
        else:
            err = (cp.stderr or cp.stdout or 'Unmount failed (close open files inside vault first).').strip()
            self._set_status(err, 'err')
        self._refresh_vaults()

    def _change_vault_password_prompt(self, item: dict):
        dlg = Adw.Window(transient_for=self, modal=True, title=f'Change Password: {item["name"]}')
        dlg.set_default_size(440, 260)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)

        old_e = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Current passphrase')
        new1 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='New passphrase')
        new2 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Confirm new passphrase')
        err = Gtk.Label(label='', xalign=0, wrap=True)
        err.add_css_class('jos-sev-err')
        for w in (old_e, new1, new2, err):
            box.append(w)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        ob = Gtk.Button(label='Update Password')
        ob.add_css_class('jos-accent-btn')

        def _do_pw(*_):
            p_old, p1, p2 = old_e.get_text(), new1.get_text(), new2.get_text()
            if p1 != p2:
                err.set_text('New passphrases do not match.')
                return
            strong, why = check_passphrase_strength(p1)
            if not strong:
                err.set_text(why)
                return
            ob.set_sensitive(False)

            def _worker():
                cp = subprocess.run(
                    ['gocryptfs', '-passwd', '-q', item['cipher_dir']],
                    input=f'{p_old}\n{p1}\n{p1}\n',
                    text=True, capture_output=True, timeout=60,
                )
                if cp.returncode == 0:
                    GLib.idle_add(lambda: (
                        dlg.close(),
                        self._set_status(f'Updated passphrase for vault "{item["name"]}".', 'ok'),
                    ))
                else:
                    msg = (cp.stderr or cp.stdout or 'Password change failed.').strip()
                    GLib.idle_add(lambda: (ob.set_sensitive(True), err.set_text(msg)))

            threading.Thread(target=_worker, daemon=True).start()

        ob.connect('clicked', _do_pw)
        btns.append(cb)
        btns.append(ob)
        box.append(btns)
        dlg.present()

    def _unlist_vault(self, item: dict):
        if is_mounted(item.get('mount_dir', '')):
            self._set_status('Lock the vault before removing it from the list.', 'warn')
            return
        vaults = [v for v in self._load_vault_registry() if v.get('id') != item.get('id')]
        self._save_vault_registry(vaults)
        self._refresh_vaults()
        self._set_status(f'Unlisted "{item["name"]}" (encrypted folder left untouched on disk).', 'ok')

    # =======================================================================
    # TAB 2: File Locker (KryptLock — .krypt streaming AES-256-GCM + legacy)
    # =======================================================================

    def _build_kryptlock_tab(self):
        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(12)
        scroll.set_child(box)

        # Auth mode panel
        auth_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        auth_card.add_css_class('jos-panel')
        hdr = Gtk.Label(label=f'KRYPTLOCK AUTHENTICATION ({KRYPT_EXT} · AES-256-GCM)', xalign=0)
        hdr.add_css_class('jos-title')
        auth_card.append(hdr)

        mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._kl_mode_pass = Gtk.CheckButton(label='Passphrase Mode (PBKDF2 600k, no keyfile needed)')
        self._kl_mode_key = Gtk.CheckButton(label='Keyfile Mode (.key — compatible with legacy KryptLock)', group=self._kl_mode_pass)
        self._kl_mode_pass.set_active(True)
        mode_row.append(self._kl_mode_pass)
        mode_row.append(self._kl_mode_key)
        auth_card.append(mode_row)

        # Passphrase inputs
        self._kl_pass_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._kl_pass_entry = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Passphrase for encrypt / decrypt', hexpand=True)
        self._kl_pass_box.append(self._kl_pass_entry)
        auth_card.append(self._kl_pass_box)

        # Keyfile controls
        self._kl_key_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._kl_key_status = Gtk.Label(label='No .key loaded in memory.', xalign=0, hexpand=True)
        self._kl_key_status.add_css_class('jos-muted')
        self._kl_key_box.append(self._kl_key_status)

        gen_key_btn = Gtk.Button(label='New 256-bit Key')
        gen_key_btn.connect('clicked', self._kl_generate_key)
        save_key_btn = Gtk.Button(label='Save .key…')
        save_key_btn.connect('clicked', self._kl_save_key)
        load_key_btn = Gtk.Button(label='Load .key…')
        load_key_btn.connect('clicked', self._kl_load_key)
        for b in (gen_key_btn, save_key_btn, load_key_btn):
            self._kl_key_box.append(b)
        self._kl_key_box.set_visible(False)
        auth_card.append(self._kl_key_box)

        def _sync_mode(*_):
            use_pass = self._kl_mode_pass.get_active()
            self._kl_pass_box.set_visible(use_pass)
            self._kl_key_box.set_visible(not use_pass)

        self._kl_mode_pass.connect('toggled', _sync_mode)
        box.append(auth_card)

        # Actions panel
        act_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        act_card.add_css_class('jos-panel')
        ahdr = Gtk.Label(label='FILE & DIRECTORY OPERATIONS', xalign=0)
        ahdr.add_css_class('jos-title')
        act_card.append(ahdr)

        self._kl_remove_orig = Gtk.CheckButton(label='Delete source file after verified encrypt/decrypt (unchecked = keep safe copy)')
        self._kl_remove_orig.set_active(False)
        act_card.append(self._kl_remove_orig)

        grid = Gtk.Grid(column_spacing=10, row_spacing=10, column_homogeneous=True)
        b_enc_f = Gtk.Button(label=f'Krypt File → {KRYPT_EXT}')
        b_enc_f.add_css_class('jos-accent-btn')
        b_enc_f.connect('clicked', lambda *_: self._kl_pick_and_run('enc_file'))

        b_dec_f = Gtk.Button(label=f'DeKrypt {KRYPT_EXT} File')
        b_dec_f.connect('clicked', lambda *_: self._kl_pick_and_run('dec_file'))

        b_enc_d = Gtk.Button(label=f'Krypt Folder → {KRYPT_EXT}')
        b_enc_d.add_css_class('jos-accent-btn')
        b_enc_d.connect('clicked', lambda *_: self._kl_pick_and_run('enc_dir'))

        b_dec_d = Gtk.Button(label=f'DeKrypt Folder ({KRYPT_EXT})')
        b_dec_d.connect('clicked', lambda *_: self._kl_pick_and_run('dec_dir'))

        grid.attach(b_enc_f, 0, 0, 1, 1)
        grid.attach(b_dec_f, 1, 0, 1, 1)
        grid.attach(b_enc_d, 0, 1, 1, 1)
        grid.attach(b_dec_d, 1, 1, 1, 1)
        act_card.append(grid)

        self._kl_progress = Gtk.ProgressBar(show_text=True, text='Idle')
        act_card.append(self._kl_progress)
        box.append(act_card)

        return scroll

    def _kl_generate_key(self, *_args):
        self._krypt_raw_key = AESGCM.generate_key(bit_length=256)
        self._kl_key_status.set_text('Fresh 256-bit AES-GCM key active in RAM (save it before encrypting!).')
        self._set_status('Generated new 256-bit AES-GCM key in RAM.', 'ok')

    def _kl_prompt_key_passphrase(self, title: str, on_done):
        dlg = Adw.Window(transient_for=self, modal=True, title=title)
        dlg.set_default_size(400, 160)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)
        pe = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Keyfile password')
        box.append(pe)
        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        ob = Gtk.Button(label='Continue')
        ob.add_css_class('jos-accent-btn')

        def _go(*_):
            txt = pe.get_text()
            if not txt:
                return
            dlg.close()
            on_done(txt)

        pe.connect('activate', _go)
        ob.connect('clicked', _go)
        btns.append(cb)
        btns.append(ob)
        box.append(btns)
        dlg.present()

    def _kl_save_key(self, *_args):
        if self._krypt_raw_key is None:
            self._set_status('Generate or load a key first.', 'warn')
            return
        fdlg = Gtk.FileDialog(title='Save Password-Protected .key File', initial_name='kryptlock.key')

        def _on_saved(d, res):
            try:
                gfile = d.save_finish(res)
                path = gfile.get_path()
            except Exception:
                return
            if not path:
                return
            if not path.endswith('.key'):
                path += '.key'

            def _write(pw):
                try:
                    save_kryptlock_keyfile(path, self._krypt_raw_key, pw)
                    self._kl_key_status.set_text(f'Active key saved to {os.path.basename(path)}')
                    self._set_status(f'Saved password-protected key to {path}', 'ok')
                except Exception as exc:
                    self._set_status(f'Save key failed: {exc}', 'err')

            self._kl_prompt_key_passphrase('Set Password for .key File', _write)

        fdlg.save(self, None, _on_saved)

    def _kl_load_key(self, *_args):
        fdlg = Gtk.FileDialog(title='Load .key File')

        def _on_opened(d, res):
            try:
                gfile = d.open_finish(res)
                path = gfile.get_path()
            except Exception:
                return
            if not path:
                return

            def _read(pw):
                try:
                    self._krypt_raw_key = load_kryptlock_keyfile(path, pw)
                    self._kl_key_status.set_text(f'Loaded key: {os.path.basename(path)}')
                    self._set_status(f'Loaded 256-bit key from {path}', 'ok')
                except Exception as exc:
                    self._set_status(f'Failed to unlock .key (wrong password?): {exc}', 'err')

            self._kl_prompt_key_passphrase(f'Unlock {os.path.basename(path)}', _read)

        fdlg.open(self, None, _on_opened)

    def _kl_pick_and_run(self, op: str):
        if self._krypt_busy:
            self._set_status('A KryptLock operation is already running…', 'warn')
            return
        use_pass = self._kl_mode_pass.get_active()
        passphrase = self._kl_pass_entry.get_text() if use_pass else None
        raw_key = None if use_pass else self._krypt_raw_key
        if use_pass and not passphrase:
            self._set_status('Enter a passphrase first (or switch to Keyfile Mode).', 'warn')
            return
        if not use_pass and raw_key is None:
            self._set_status('Generate or load a .key file first.', 'warn')
            return

        rm_orig = self._kl_remove_orig.get_active()
        fdlg = Gtk.FileDialog()
        if op in ('enc_file', 'dec_file'):
            fdlg.set_title('Select File to Encrypt' if op == 'enc_file' else f'Select {KRYPT_EXT} File to Decrypt')

            def _cb(d, res):
                try:
                    path = d.open_finish(res).get_path()
                except Exception:
                    return
                if path:
                    self._kl_run_worker(op, [path], passphrase, raw_key, rm_orig)

            fdlg.open(self, None, _cb)
        else:
            fdlg.set_title('Select Folder to Encrypt' if op == 'enc_dir' else f'Select Folder to Decrypt ({KRYPT_EXT})')

            def _cb(d, res):
                try:
                    folder = d.select_folder_finish(res).get_path()
                except Exception:
                    return
                if not folder:
                    return
                targets = []
                for r, _dirs, files in os.walk(folder):
                    for fn in files:
                        fp = os.path.join(r, fn)
                        if op == 'enc_dir' and not fn.endswith(KRYPT_EXT):
                            targets.append(fp)
                        elif op == 'dec_dir' and fn.endswith(KRYPT_EXT):
                            targets.append(fp)
                if not targets:
                    self._set_status('No matching files found in that folder.', 'warn')
                    return
                self._kl_run_worker(op, targets, passphrase, raw_key, rm_orig)

            fdlg.select_folder(self, None, _cb)

    def _kl_run_worker(self, op: str, paths: list, passphrase, raw_key, remove_orig: bool):
        self._krypt_busy = True
        total = len(paths)
        self._kl_progress.set_fraction(0.0)
        self._kl_progress.set_text(f'0 / {total}')
        self._set_status(f'Running KryptLock on {total} file(s)…', 'warn')

        def _worker():
            ok_count = 0
            errors = []
            for idx, p in enumerate(paths, start=1):
                try:
                    if op in ('enc_file', 'enc_dir'):
                        encrypt_file_krypt(p, passphrase=passphrase, raw_key=raw_key, remove_source=remove_orig)
                    else:
                        decrypt_file_krypt(p, passphrase=passphrase, raw_key=raw_key, remove_source=remove_orig)
                    ok_count += 1
                except Exception as exc:
                    errors.append(f'{os.path.basename(p)}: {exc}')
                frac = idx / total
                GLib.idle_add(lambda f=frac, i=idx: (
                    self._kl_progress.set_fraction(f),
                    self._kl_progress.set_text(f'{i} / {total}'),
                ))

            def _done():
                self._krypt_busy = False
                if errors:
                    self._set_status(f'Completed {ok_count}/{total} ({len(errors)} failed: {errors[0]})', 'err')
                else:
                    self._set_status(f'KryptLock succeeded on {ok_count}/{total} file(s).', 'ok')

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    # =======================================================================
    # TAB 3: PassSave (RAM-only encrypted credential & GPG vault)
    # =======================================================================

    def _build_passsave_tab(self):
        self._ps_stack = Gtk.Stack(vexpand=True, hexpand=True)
        self._ps_stack.add_named(self._build_ps_locked_view(), 'locked')
        self._ps_stack.add_named(self._build_ps_unlocked_view(), 'unlocked')
        self._ps_stack.set_visible_child_name('locked')
        return self._ps_stack

    def _build_ps_locked_view(self):
        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class('jos-panel')
        card.set_size_request(440, -1)

        self._ps_lock_title = Gtk.Label(xalign=0)
        self._ps_lock_title.add_css_class('jos-title')
        card.append(self._ps_lock_title)

        self._ps_lock_hint = Gtk.Label(xalign=0, wrap=True)
        self._ps_lock_hint.add_css_class('jos-muted')
        card.append(self._ps_lock_hint)

        self._ps_pw1 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Master Passphrase')
        self._ps_pw2 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Confirm Master Passphrase')
        self._ps_lock_err = Gtk.Label(label='', xalign=0, wrap=True)
        self._ps_lock_err.add_css_class('jos-sev-err')
        card.append(self._ps_pw1)
        card.append(self._ps_pw2)
        card.append(self._ps_lock_err)

        self._ps_unlock_btn = Gtk.Button(label='Unlock Vault')
        self._ps_unlock_btn.add_css_class('jos-accent-btn')
        self._ps_unlock_btn.connect('clicked', self._on_ps_unlock_clicked)
        self._ps_pw1.connect('activate', self._on_ps_unlock_clicked)
        self._ps_pw2.connect('activate', self._on_ps_unlock_clicked)
        card.append(self._ps_unlock_btn)

        center.append(card)
        self._sync_ps_lock_prompt()
        return center

    def _sync_ps_lock_prompt(self):
        exists = os.path.isfile(PASSSAVE_FILE)
        if exists:
            self._ps_lock_title.set_text('UNLOCK PASSSAVE VAULT')
            self._ps_lock_hint.set_text(
                f'Vault: {PASSSAVE_FILE}\nSecrets decrypt strictly in RAM and auto-lock after 5 minutes of inactivity.'
            )
            self._ps_pw2.set_visible(False)
            self._ps_unlock_btn.set_label('Unlock Vault')
        else:
            self._ps_lock_title.set_text('CREATE PASSSAVE MASTER VAULT')
            self._ps_lock_hint.set_text(
                'Choose a strong master passphrase to protect your offline PassSave vault. Never stored or logged anywhere.'
            )
            self._ps_pw2.set_visible(True)
            self._ps_unlock_btn.set_label('Create Encrypted Vault')

    def _on_ps_unlock_clicked(self, *_args):
        self._ps_lock_err.set_text('')
        p1 = self._ps_pw1.get_text()
        exists = os.path.isfile(PASSSAVE_FILE)
        if not exists:
            p2 = self._ps_pw2.get_text()
            if p1 != p2:
                self._ps_lock_err.set_text('Master passphrases do not match.')
                return
            strong, why = check_passphrase_strength(p1)
            if not strong:
                self._ps_lock_err.set_text(why)
                return
            salt = os.urandom(16)
            key = derive_aes_key(p1, salt, PBKDF2_ITERS)
            data = {'version': 1, 'records': []}
            try:
                atomic_write_private(PASSSAVE_FILE, encrypt_passsave_bytes(data, key, salt))
            except Exception as exc:
                self._ps_lock_err.set_text(f'Failed to create vault: {exc}')
                return
            self._ps_key, self._ps_salt, self._ps_data = key, salt, data
        else:
            if not p1:
                self._ps_lock_err.set_text('Enter your master passphrase.')
                return
            try:
                with open(PASSSAVE_FILE, 'rb') as fh:
                    blob = fh.read()
                data, key, salt = decrypt_passsave_bytes(blob, p1)
                self._ps_key, self._ps_salt, self._ps_data = key, salt, data
            except Exception:
                self._ps_lock_err.set_text('Incorrect master passphrase or corrupted vault.')
                return

        self._ps_pw1.set_text('')
        self._ps_pw2.set_text('')
        self._ps_last_activity = time.monotonic()
        self._ps_stack.set_visible_child_name('unlocked')
        self._refresh_ps_records()
        self._refresh_gpg_keys()
        self._set_status('PassSave vault unlocked in RAM.', 'ok')

    def _save_ps_vault(self):
        if self._ps_key is None or self._ps_data is None:
            return
        self._ps_last_activity = time.monotonic()
        blob = encrypt_passsave_bytes(self._ps_data, self._ps_key, self._ps_salt)
        atomic_write_private(PASSSAVE_FILE, blob)

    def _lock_passsave(self, silent=False):
        self._ps_key = None
        self._ps_salt = None
        self._ps_data = None
        if hasattr(self, '_ps_records_box'):
            while (c := self._ps_records_box.get_first_child()) is not None:
                self._ps_records_box.remove(c)
        if hasattr(self, '_ps_stack'):
            self._sync_ps_lock_prompt()
            self._ps_stack.set_visible_child_name('locked')
        if not silent:
            self._set_status('PassSave vault locked and wiped from RAM.', 'ok')

    def _check_passsave_idle(self):
        if self._ps_key is not None and (time.monotonic() - self._ps_last_activity) >= AUTO_LOCK_SECONDS:
            self._lock_passsave(silent=False)
            self._set_status('PassSave auto-locked after 5 minutes of inactivity.', 'warn')
        return GLib.SOURCE_CONTINUE

    def _build_ps_unlocked_view(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(12)

        # Toolbar
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._ps_search = Gtk.SearchEntry(placeholder_text='Search accounts, cards, PINs, contacts…', hexpand=True)
        self._ps_search.connect('search-changed', lambda *_: self._refresh_ps_records())
        bar.append(self._ps_search)

        add_btn = Gtk.Button(label='+ Add Entry…')
        add_btn.add_css_class('jos-accent-btn')
        add_btn.connect('clicked', self._open_ps_add_chooser)
        bar.append(add_btn)

        gpg_btn = Gtk.Button(label='New GPG Key…')
        gpg_btn.set_sensitive(bool(shutil.which('gpg')))
        gpg_btn.connect('clicked', self._open_gpg_create_dialog)
        bar.append(gpg_btn)

        chpw_btn = Gtk.Button(label='Master Pass')
        chpw_btn.connect('clicked', self._open_ps_change_master_dialog)
        bar.append(chpw_btn)

        lock_btn = Gtk.Button(label='Lock Now')
        lock_btn.connect('clicked', lambda *_: self._lock_passsave(False))
        bar.append(lock_btn)
        box.append(bar)

        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        scroll.set_child(content)

        self._ps_records_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.append(self._ps_records_box)

        # Local GPG keys section
        gpg_hdr = Gtk.Label(label='LOCAL GPG KEYS (GnuPG)', xalign=0)
        gpg_hdr.add_css_class('jos-title')
        gpg_hdr.set_margin_top(6)
        content.append(gpg_hdr)
        self._gpg_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.append(self._gpg_box)

        box.append(scroll)
        return box

    def _refresh_ps_records(self):
        self._ps_last_activity = time.monotonic()
        while (c := self._ps_records_box.get_first_child()) is not None:
            self._ps_records_box.remove(c)
        if not self._ps_data:
            return
        q = (self._ps_search.get_text() or '').strip().lower()
        records = self._ps_data.get('records', [])
        shown = 0
        for rec in records:
            hay = ' '.join([
                str(rec.get('type', '')),
                str(rec.get('fields', {}).get('Name', '')),
                str(rec.get('fields', {}).get('Username', '')),
                str(rec.get('fields', {}).get('Email', '')),
                str(rec.get('fields', {}).get('Website', '')),
            ]).lower()
            if q and q not in hay:
                continue
            shown += 1
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            card.add_css_class('jos-panel')

            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            name = rec.get('fields', {}).get('Name', 'Untitled')
            rtype = rec.get('type', 'Entry')
            title = Gtk.Label(xalign=0)
            title.set_markup(f'<span weight="bold">{escape_markup(name)}</span>')
            col.append(title)
            sub_bits = [rtype]
            for k in ('Username', 'Email', 'Website', 'Issuer', 'Company'):
                v = rec.get('fields', {}).get(k)
                if v:
                    sub_bits.append(v)
                    break
            sub = Gtk.Label(label=' · '.join(sub_bits), xalign=0, ellipsize=3)
            sub.add_css_class('jos-muted')
            col.append(sub)
            card.append(col)

            v_btn = Gtk.Button(label='View')
            v_btn.add_css_class('jos-accent-btn')
            v_btn.connect('clicked', lambda _b, r=rec: self._open_ps_record_dialog(r, editable=False))
            e_btn = Gtk.Button(label='Edit')
            e_btn.connect('clicked', lambda _b, r=rec: self._open_ps_record_dialog(r, editable=True))
            d_btn = Gtk.Button(label='Delete')
            d_btn.connect('clicked', lambda _b, r=rec: self._delete_ps_record(r))
            for b in (v_btn, e_btn, d_btn):
                b.set_valign(Gtk.Align.CENTER)
                card.append(b)
            self._ps_records_box.append(card)

        if shown == 0:
            lbl = Gtk.Label(
                label='No matching entries.' if q else 'Vault is empty. Click "+ Add Entry…" to store accounts, cards, PINs, IDs, or notes.',
                xalign=0,
            )
            lbl.add_css_class('jos-muted')
            self._ps_records_box.append(lbl)

    def _copy_secret_with_autoclear(self, text: str, label: str):
        self._ps_last_activity = time.monotonic()
        display = Gdk.Display.get_default()
        if not display:
            return
        cb = display.get_clipboard()
        cb.set(text)
        self._last_copied_secret = text
        if self._clip_clear_timer:
            GLib.source_remove(self._clip_clear_timer)

        def _clear():
            self._clip_clear_timer = 0
            try:
                cb.set('')
            except Exception:
                pass
            self._last_copied_secret = None
            self._set_status('Clipboard auto-cleared after 20s.', 'muted')
            return GLib.SOURCE_REMOVE

        self._clip_clear_timer = GLib.timeout_add_seconds(20, _clear)
        self._set_status(f'Copied {label} to clipboard (auto-clears in 20s).', 'ok')

    def _open_ps_add_chooser(self, *_args):
        self._ps_last_activity = time.monotonic()
        dlg = Adw.Window(transient_for=self, modal=True, title='Choose Entry Type')
        dlg.set_default_size(380, 420)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(14)
        dlg.set_content(box)
        for rtype in RECORD_SCHEMAS.keys():
            b = Gtk.Button(label=rtype)
            b.connect('clicked', lambda _btn, rt=rtype: (dlg.close(), self._open_ps_record_dialog({'id': None, 'type': rt, 'fields': {}}, editable=True)))
            box.append(b)
        dlg.present()

    def _open_ps_record_dialog(self, rec: dict, editable: bool):
        self._ps_last_activity = time.monotonic()
        rtype = rec.get('type', 'Online Account')
        schema = RECORD_SCHEMAS.get(rtype, [('Name', False), ('Secret', True)])
        fields = rec.get('fields', {})

        dlg = Adw.Window(
            transient_for=self, modal=True,
            title=f'{"Edit" if editable else "View"} {rtype}',
        )
        dlg.set_default_size(520, 440)
        dlg.add_css_class('jos-app')
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(outer, f'set_margin_{m}')(16)
        dlg.set_content(outer)

        grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        inputs = {}
        for row_i, (fname, is_secret) in enumerate(schema):
            grid.attach(Gtk.Label(label=f'{fname}:', xalign=0), 0, row_i, 1, 1)
            val = str(fields.get(fname, ''))
            if editable:
                if is_secret:
                    ent = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True)
                    ent.set_text(val)
                else:
                    ent = Gtk.Entry(text=val, hexpand=True)
                grid.attach(ent, 1, row_i, 1, 1)
                inputs[fname] = ent
                if fname == 'Password':
                    gen_b = Gtk.Button(label='Generate')
                    gen_b.connect('clicked', lambda _b, e=ent: e.set_text(generate_strong_password()))
                    grid.attach(gen_b, 2, row_i, 1, 1)
            else:
                lbl = Gtk.Label(label=('••••••••' if (is_secret and val) else val), xalign=0, hexpand=True, selectable=not is_secret)
                lbl.add_css_class('jos-mono')
                grid.attach(lbl, 1, row_i, 1, 1)
                if is_secret and val:
                    state = {'shown': False}
                    rev = Gtk.Button(label='Show')

                    def _toggle(_b, st=state, l=lbl, v=val, bt=rev):
                        st['shown'] = not st['shown']
                        l.set_text(v if st['shown'] else '••••••••')
                        bt.set_label('Hide' if st['shown'] else 'Show')

                    rev.connect('clicked', _toggle)
                    grid.attach(rev, 2, row_i, 1, 1)
                if val:
                    cp_b = Gtk.Button(label='Copy')
                    cp_b.connect('clicked', lambda _b, v=val, fn=fname: self._copy_secret_with_autoclear(v, fn))
                    grid.attach(cp_b, 3 if (is_secret and val) else 2, row_i, 1, 1)
        outer.append(grid)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Close' if not editable else 'Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        btns.append(cb)

        if editable:
            sb = Gtk.Button(label='Save to Encrypted Vault')
            sb.add_css_class('jos-accent-btn')

            def _save(*_):
                new_fields = {k: w.get_text().strip() for k, w in inputs.items()}
                if not new_fields.get('Name'):
                    self._set_status('Name field is required.', 'warn')
                    return
                if rec.get('id') is None:
                    self._ps_data.setdefault('records', []).append({
                        'id': str(uuid.uuid4()),
                        'type': rtype,
                        'fields': new_fields,
                    })
                else:
                    rec['fields'] = new_fields
                self._save_ps_vault()
                dlg.close()
                self._refresh_ps_records()
                self._set_status(f'Saved "{new_fields["Name"]}" to encrypted PassSave vault.', 'ok')

            sb.connect('clicked', _save)
            btns.append(sb)
        outer.append(btns)
        dlg.present()

    def _delete_ps_record(self, rec: dict):
        name = rec.get('fields', {}).get('Name', 'Entry')
        dlg = Adw.MessageDialog(
            transient_for=self,
            heading=f'Delete "{name}"?',
            body='This permanently removes the entry from your encrypted PassSave vault.',
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('delete', 'Delete')
        dlg.set_response_appearance('delete', Adw.ResponseAppearance.DESTRUCTIVE)

        def _resp(_d, r):
            if r == 'delete' and self._ps_data:
                self._ps_data['records'] = [x for x in self._ps_data.get('records', []) if x.get('id') != rec.get('id')]
                self._save_ps_vault()
                self._refresh_ps_records()
                self._set_status(f'Deleted "{name}".', 'ok')

        dlg.connect('response', _resp)
        dlg.present()

    def _open_ps_change_master_dialog(self, *_args):
        dlg = Adw.Window(transient_for=self, modal=True, title='Change PassSave Master Passphrase')
        dlg.set_default_size(420, 220)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)
        p1 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='New master passphrase')
        p2 = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text='Confirm new master passphrase')
        err = Gtk.Label(label='', xalign=0, wrap=True)
        err.add_css_class('jos-sev-err')
        for w in (p1, p2, err):
            box.append(w)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        ob = Gtk.Button(label='Re-Encrypt Vault')
        ob.add_css_class('jos-accent-btn')

        def _go(*_):
            a, b = p1.get_text(), p2.get_text()
            if a != b:
                err.set_text('Passphrases do not match.')
                return
            strong, why = check_passphrase_strength(a)
            if not strong:
                err.set_text(why)
                return
            self._ps_salt = os.urandom(16)
            self._ps_key = derive_aes_key(a, self._ps_salt, PBKDF2_ITERS)
            self._save_ps_vault()
            dlg.close()
            self._set_status('Re-encrypted PassSave vault with new master passphrase.', 'ok')

        ob.connect('clicked', _go)
        btns.append(cb)
        btns.append(ob)
        box.append(btns)
        dlg.present()

    def _refresh_gpg_keys(self):
        while (c := self._gpg_box.get_first_child()) is not None:
            self._gpg_box.remove(c)
        if not shutil.which('gpg'):
            lbl = Gtk.Label(label='gpg not installed.', xalign=0)
            lbl.add_css_class('jos-muted')
            self._gpg_box.append(lbl)
            return
        try:
            cp = subprocess.run(['gpg', '--list-keys', '--with-colons'], capture_output=True, text=True, timeout=10)
            keys = []
            cur_fpr = None
            for line in cp.stdout.splitlines():
                parts = line.split(':')
                if parts[0] == 'pub' and len(parts) > 4:
                    cur_fpr = parts[4]
                elif parts[0] == 'uid' and len(parts) > 9 and cur_fpr:
                    keys.append((cur_fpr, parts[9]))
                    cur_fpr = None
        except Exception:
            keys = []

        if not keys:
            lbl = Gtk.Label(label='No local GPG keys found. Click "New GPG Key…" to generate one.', xalign=0)
            lbl.add_css_class('jos-muted')
            self._gpg_box.append(lbl)
            return

        for key_id, uid in keys:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.add_css_class('jos-panel')
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            col.append(Gtk.Label(label=uid, xalign=0, ellipsize=3))
            id_lbl = Gtk.Label(label=f'Key ID: {key_id}', xalign=0)
            id_lbl.add_css_class('jos-mono')
            id_lbl.add_css_class('jos-muted')
            col.append(id_lbl)
            row.append(col)

            exp_b = Gtk.Button(label='Export .asc…', valign=Gtk.Align.CENTER)
            exp_b.connect('clicked', lambda _b, kid=key_id: self._export_gpg_public(kid))
            row.append(exp_b)
            self._gpg_box.append(row)

    def _open_gpg_create_dialog(self, *_args):
        dlg = Adw.Window(transient_for=self, modal=True, title='Generate Local GPG Key')
        dlg.set_default_size(420, 220)
        dlg.add_css_class('jos-app')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(box, f'set_margin_{m}')(16)
        dlg.set_content(box)
        rn = Gtk.Entry(placeholder_text='Real Name')
        em = Gtk.Entry(placeholder_text='Email address')
        err = Gtk.Label(label='', xalign=0, wrap=True)
        err.add_css_class('jos-sev-err')
        for w in (rn, em, err):
            box.append(w)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda *_: dlg.close())
        ob = Gtk.Button(label='Generate Key')
        ob.add_css_class('jos-accent-btn')

        def _gen(*_):
            name, email = rn.get_text().strip(), em.get_text().strip()
            if not name or '@' not in email:
                err.set_text('Enter a valid name and email.')
                return
            ob.set_sensitive(False)

            def _worker():
                batch = (
                    'Key-Type: eddsa\n'
                    'Key-Curve: ed25519\n'
                    f'Name-Real: {name}\n'
                    f'Name-Email: {email}\n'
                    'Expire-Date: 0\n'
                    '%no-protection\n'
                    '%commit\n'
                )
                cp = subprocess.run(['gpg', '--batch', '--gen-key'], input=batch, text=True, capture_output=True, timeout=60)
                if cp.returncode == 0:
                    GLib.idle_add(lambda: (
                        dlg.close(),
                        self._refresh_gpg_keys(),
                        self._set_status(f'Generated GPG key for {name} <{email}>.', 'ok'),
                    ))
                else:
                    msg = (cp.stderr or cp.stdout or 'GPG key generation failed.').strip()
                    GLib.idle_add(lambda: (ob.set_sensitive(True), err.set_text(msg)))

            threading.Thread(target=_worker, daemon=True).start()

        ob.connect('clicked', _gen)
        btns.append(cb)
        btns.append(ob)
        box.append(btns)
        dlg.present()

    def _export_gpg_public(self, key_id: str):
        fdlg = Gtk.FileDialog(title='Export Public GPG Key', initial_name=f'{key_id}.asc')

        def _on_save(d, res):
            try:
                path = d.save_finish(res).get_path()
            except Exception:
                return
            if not path:
                return
            cp = subprocess.run(['gpg', '--armor', '--export', key_id], capture_output=True)
            if cp.returncode == 0 and cp.stdout:
                with open(path, 'wb') as fh:
                    fh.write(cp.stdout)
                self._set_status(f'Exported public GPG key to {path}', 'ok')
            else:
                self._set_status('Failed to export GPG key.', 'err')

        fdlg.save(self, None, _on_save)


class SecurityVaultApp(Adw.Application):
    def __init__(self, initial_tab='vault', pinned=False):
        app_id = 'org.jos.SecVaultSlot' if pinned else 'org.jos.SecurityVault'
        super().__init__(application_id=app_id)
        self._initial_tab = initial_tab
        self._pinned = pinned

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = SecurityVaultWindow(self, initial_tab=self._initial_tab)
            if self._pinned:
                win.set_decorated(False)
                win.set_title('J_OS-Sec Vault')
        win.present()


def main():
    parser = argparse.ArgumentParser(description='J_OS Security Vault')
    parser.add_argument('--tab', default='vault', choices=['vault', 'kryptlock', 'passsave'])
    parser.add_argument('--pinned', action='store_true', help='Run as embedded J_OS-Sec workspace widget')
    args, unknown = parser.parse_known_args()
    app = SecurityVaultApp(initial_tab=args.tab, pinned=args.pinned)
    return app.run([sys.argv[0]] + unknown)


if __name__ == '__main__':
    sys.exit(main())
