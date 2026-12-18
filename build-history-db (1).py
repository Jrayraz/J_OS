#!/usr/bin/env python3
"""Build & populate /home/drrosenbum/J_OS/j_os_history.db from all Antigravity
internal conversation logs, J_OS build reports, logs, packages, ISOs, and
project documentation.

All chat and build records carry ISO-8601 UTC timestamps (`timestamp_utc`) plus
Unix epoch seconds (`timestamp_epoch`) and local timestamps (`timestamp_local`)
so future models can query any exact time range or milestone directly via SQL.
"""

import datetime
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys

JOS_ROOT = '/home/drrosenbum/J_OS'
DB_PATH = os.path.join(JOS_ROOT, 'j_os_history.db')

# All discovered internal Antigravity transcript sources (deduplicated cleanly by
# conversation_id + branch + step_index + timestamp_utc).
TRANSCRIPT_SOURCES = [
    (
        'b62b8b21-682a-46b9-95ea-d69ebdbb7cb1',
        'active-nvme',
        'Primary J_OS Desktop conversation (Dec 11-13 shared + Dec 16 NVMe recovery, fixes, onboarding wizard & ISO rewrite)',
        '/home/drrosenbum/.gemini/antigravity/brain/b62b8b21-682a-46b9-95ea-d69ebdbb7cb1/.system_generated/logs/transcript_full.jsonl',
    ),
    (
        'b62b8b21-682a-46b9-95ea-d69ebdbb7cb1',
        'recovered-sd-dec14-16',
        'Recovered Dec 14-16 branch of primary J_OS conversation (chroot ISO 2.0.4-2.0.7 builds, dconf/preinst/cdrom fixes, VM runs)',
        '/home/drrosenbum/Documents/.gemini/antigravity/brain/b62b8b21-682a-46b9-95ea-d69ebdbb7cb1/.system_generated/logs/transcript_full.jsonl',
    ),
    (
        '20e6794e-df16-4bcb-b709-3aa1299625ac',
        'active-nvme',
        'Auxiliary J_OS VM check conversation (Dec 16 18:59)',
        '/home/drrosenbum/.gemini/antigravity/brain/20e6794e-df16-4bcb-b709-3aa1299625ac/.system_generated/logs/transcript_full.jsonl',
    ),
    (
        'a3124c55-d8c9-4389-b394-1dd5af126179',
        'recovered-sd-dec14',
        'Recovered Dec 14 auxiliary J_OS session',
        '/home/drrosenbum/Documents/.gemini/antigravity/brain/a3124c55-d8c9-4389-b394-1dd5af126179/.system_generated/logs/transcript_full.jsonl',
    ),
]

LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=-6))


def parse_iso_ts(ts_str):
    if not ts_str:
        return None, None, None
    s = str(ts_str).strip()
    try:
        dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        dt_utc = dt.astimezone(datetime.timezone.utc)
        dt_local = dt_utc.astimezone(LOCAL_TZ)
        return (
            dt_utc.strftime('%Y-%m-%dT%H:%M:%SZ'),
            dt_local.strftime('%Y-%m-%dT%H:%M:%S-06:00'),
            int(dt_utc.timestamp()),
        )
    except Exception:
        return s, None, None


def mtime_timestamps(path):
    st = os.stat(path)
    dt_utc = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc)
    dt_local = dt_utc.astimezone(LOCAL_TZ)
    return (
        dt_utc.strftime('%Y-%m-%dT%H:%M:%SZ'),
        dt_local.strftime('%Y-%m-%dT%H:%M:%S-06:00'),
        int(dt_utc.timestamp()),
        st.st_size,
    )


def sha256_file(path, limit_mb=None):
    size = os.path.getsize(path)
    if limit_mb is not None and size > limit_mb * 1024 * 1024:
        return None
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def extract_user_text(raw_content):
    if not raw_content:
        return ''
    m = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', raw_content, re.DOTALL)
    if m:
        return m.group(1).strip()
    return raw_content.strip()


def init_schema(con):
    con.executescript("""
    PRAGMA journal_mode = WAL;
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS project_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        category TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL,
        updated_at_local TEXT NOT NULL,
        updated_epoch INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        description TEXT,
        source_path TEXT NOT NULL,
        first_timestamp_utc TEXT,
        last_timestamp_utc TEXT,
        step_count INTEGER DEFAULT 0,
        user_turn_count INTEGER DEFAULT 0,
        UNIQUE(conversation_id, branch)
    );

    CREATE TABLE IF NOT EXISTS chat_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        step_index INTEGER NOT NULL,
        timestamp_utc TEXT NOT NULL,
        timestamp_local TEXT,
        timestamp_epoch INTEGER,
        event_type TEXT NOT NULL,
        source TEXT,
        status TEXT,
        model TEXT,
        user_text TEXT,
        assistant_text TEXT,
        thinking_text TEXT,
        tool_calls_json TEXT,
        error_text TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        cache_read_tokens INTEGER,
        media_json TEXT,
        raw_content TEXT,
        UNIQUE(conversation_id, branch, step_index, timestamp_utc)
    );

    CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_history(timestamp_utc);
    CREATE INDEX IF NOT EXISTS idx_chat_epoch ON chat_history(timestamp_epoch);
    CREATE INDEX IF NOT EXISTS idx_chat_type ON chat_history(event_type);
    CREATE INDEX IF NOT EXISTS idx_chat_conv ON chat_history(conversation_id, branch, step_index);

    CREATE TABLE IF NOT EXISTS build_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        artifact_type TEXT NOT NULL,       -- 'deb', 'iso', 'build_log', 'iso_report', 'vm_console_log', 'snapshot', 'autoinstall_config'
        version TEXT,
        name TEXT NOT NULL,
        path TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,              -- 'current', 'stale', 'archived', 'superseded', 'truncated', 'log'
        timestamp_utc TEXT NOT NULL,
        timestamp_local TEXT NOT NULL,
        timestamp_epoch INTEGER NOT NULL,
        size_bytes INTEGER,
        sha256 TEXT,
        summary TEXT,
        content_excerpt TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_build_ts ON build_history(timestamp_utc);
    CREATE INDEX IF NOT EXISTS idx_build_epoch ON build_history(timestamp_epoch);
    CREATE INDEX IF NOT EXISTS idx_build_type_ver ON build_history(artifact_type, version);

    CREATE TABLE IF NOT EXISTS decisions_and_fixes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp_utc TEXT NOT NULL,
        timestamp_local TEXT NOT NULL,
        timestamp_epoch INTEGER NOT NULL,
        category TEXT NOT NULL,            -- 'bugfix', 'architecture', 'constraint', 'deferred', 'milestone'
        component TEXT NOT NULL,
        title TEXT NOT NULL,
        root_cause TEXT,
        resolution TEXT,
        files_affected TEXT,
        status TEXT NOT NULL               -- 'resolved', 'active_constraint', 'paused', 'pending_verification'
    );

    CREATE INDEX IF NOT EXISTS idx_fixes_ts ON decisions_and_fixes(timestamp_utc);
    CREATE INDEX IF NOT EXISTS idx_fixes_cat ON decisions_and_fixes(category, status);

    CREATE TABLE IF NOT EXISTS artifacts_and_docs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,                -- 'user_upload', 'vm_screenshot', 'project_doc', 'homai_note'
        name TEXT NOT NULL,
        path TEXT NOT NULL UNIQUE,
        timestamp_utc TEXT NOT NULL,
        timestamp_local TEXT NOT NULL,
        timestamp_epoch INTEGER NOT NULL,
        size_bytes INTEGER,
        mime_or_ext TEXT,
        content_text TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_artifacts_ts ON artifacts_and_docs(timestamp_utc);

    CREATE TABLE IF NOT EXISTS next_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        priority INTEGER NOT NULL,
        phase TEXT NOT NULL,
        title TEXT NOT NULL,
        details TEXT NOT NULL,
        gate_condition TEXT,
        status TEXT NOT NULL,              -- 'in_progress', 'ready_when_vm_passes', 'deferred'
        created_at_utc TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS to_do (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        slug TEXT NOT NULL UNIQUE,
        priority INTEGER NOT NULL,
        phase TEXT NOT NULL,
        title TEXT NOT NULL,
        spec_document TEXT NOT NULL,
        status TEXT NOT NULL,              -- 'queued_next_phase', 'in_progress', 'done'
        timestamp_utc TEXT NOT NULL,
        timestamp_local TEXT NOT NULL,
        timestamp_epoch INTEGER NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_todo_prio ON to_do(priority, status);

    -- Full-text search index over chat_history for fast model lookups
    CREATE VIRTUAL TABLE IF NOT EXISTS chat_history_fts USING fts5(
        conversation_id UNINDEXED,
        branch UNINDEXED,
        timestamp_utc UNINDEXED,
        event_type UNINDEXED,
        user_text,
        assistant_text,
        thinking_text,
        tool_calls_json,
        content='chat_history',
        content_rowid='id'
    );
    """)


def ingest_chats(con):
    # Track steps 0..347 from active-nvme so recovered-sd-dec14-16 only adds its unique diverged steps (>= 348)
    seen_shared_steps = set()

    for conv_id, branch, desc, path in TRANSCRIPT_SOURCES:
        if not os.path.isfile(path):
            print(f'Skipping missing transcript: {path}', file=sys.stderr)
            continue

        first_ts = None
        last_ts = None
        step_cnt = 0
        user_cnt = 0

        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue

                step_idx = int(rec.get('step_index', -1))
                ts_utc, ts_local, ts_epoch = parse_iso_ts(rec.get('created_at'))
                if not ts_utc:
                    ts_utc = '1970-01-01T00:00:00Z'
                    ts_epoch = 0

                # Deduplicate identical pre-divergence steps (0..347) between active-nvme and recovered-sd-dec14-16
                dedup_key = (conv_id, step_idx, ts_utc)
                if conv_id == 'b62b8b21-682a-46b9-95ea-d69ebdbb7cb1':
                    if branch == 'active-nvme':
                        seen_shared_steps.add(dedup_key)
                    elif branch == 'recovered-sd-dec14-16' and dedup_key in seen_shared_steps:
                        continue

                etype = rec.get('type') or 'UNKNOWN'
                raw_content = rec.get('content')
                if isinstance(raw_content, (dict, list)):
                    raw_content = json.dumps(raw_content, ensure_ascii=False)
                elif raw_content is not None:
                    raw_content = str(raw_content)

                user_text = extract_user_text(raw_content) if etype == 'USER_INPUT' else None
                assistant_text = raw_content if etype == 'PLANNER_RESPONSE' else None
                thinking_text = rec.get('thinking')
                tool_calls = rec.get('tool_calls')
                tool_calls_json = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
                media = rec.get('media')
                media_json = json.dumps(media, ensure_ascii=False) if media else None
                err = rec.get('error')
                if isinstance(err, (dict, list)):
                    err = json.dumps(err, ensure_ascii=False)

                con.execute(
                    """
                    INSERT OR IGNORE INTO chat_history (
                        conversation_id, branch, step_index,
                        timestamp_utc, timestamp_local, timestamp_epoch,
                        event_type, source, status, model,
                        user_text, assistant_text, thinking_text,
                        tool_calls_json, error_text,
                        input_tokens, output_tokens, cache_read_tokens,
                        media_json, raw_content
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conv_id, branch, step_idx,
                        ts_utc, ts_local, ts_epoch,
                        etype, rec.get('source'), rec.get('status'), rec.get('model'),
                        user_text, assistant_text, thinking_text,
                        tool_calls_json, err,
                        rec.get('input_tokens'), rec.get('output_tokens'), rec.get('cache_read_tokens'),
                        media_json, raw_content if etype not in ('USER_INPUT', 'PLANNER_RESPONSE') else None,
                    ),
                )

                step_cnt += 1
                if etype == 'USER_INPUT':
                    user_cnt += 1
                if not first_ts or ts_utc < first_ts:
                    first_ts = ts_utc
                if not last_ts or ts_utc > last_ts:
                    last_ts = ts_utc

        con.execute(
            """
            INSERT OR REPLACE INTO conversations (
                conversation_id, branch, description, source_path,
                first_timestamp_utc, last_timestamp_utc, step_count, user_turn_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (conv_id, branch, desc, path, first_ts, last_ts, step_cnt, user_cnt),
        )


def infer_version(name):
    m = re.search(r'(\d+\.\d+\.\d+)', name)
    return m.group(1) if m else None


def read_report_sha(report_path):
    if not os.path.isfile(report_path):
        return None
    txt = open(report_path, 'r', encoding='utf-8', errors='replace').read()
    m = re.search(r'SHA-256:\*\*\s*`([0-9a-f]{64})`', txt)
    return m.group(1) if m else None


def ingest_builds(con):
    # 1. Debian packages (.deb)
    for p in sorted(glob.glob(os.path.join(JOS_ROOT, 'j-os-desktop_*.deb'))):
        name = os.path.basename(p)
        ver = infer_version(name)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        sha = sha256_file(p)
        if name == 'j-os-desktop_2.0.6_all.deb':
            status = 'current'
            summary = 'Current J_OS Desktop 2.0.6 deb: dynamic onboarding wizard, Wayland WS2 adoption/sizing fix, Ubuntu Dock Proxy filter, 1280x800 polish, zero hardcoded webapps.'
        elif 'stale-' in name:
            status = 'stale'
            summary = 'Archived pre-onboarding 2.0.6 deb preserved per user policy (deprecated, not deleted).'
        else:
            status = 'archived'
            summary = f'Historical J_OS Desktop {ver} deb package (deprecated, preserved).'
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ('deb', ver, name, p, status, ts_utc, ts_local, ts_epoch, sz, sha, summary, None),
        )

    # 2. ISO images
    iso_reports = {
        infer_version(os.path.basename(rp)): rp
        for rp in glob.glob(os.path.join(JOS_ROOT, 'system/build/J_OS-iso-*-report.md'))
        if infer_version(os.path.basename(rp))
    }
    for p in sorted(glob.glob(os.path.join(JOS_ROOT, 'system/iso/output/*'))):
        if not os.path.isfile(p):
            continue
        name = os.path.basename(p)
        ver = infer_version(name)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        sha = read_report_sha(iso_reports[ver]) if ver in iso_reports and not name.endswith('truncated-on-sd') else None
        if name == 'J_OS-desktop-2.0.7-amd64.iso':
            status = 'current'
            summary = 'Current chroot-baked Ubuntu 26.04.1 + J_OS 2.0.6 deb ISO with streamlined installer, offline-install mirror fallback, dynamic onboarding wizard, and Wayland WS2 sizing fix.'
        elif 'truncated' in name:
            status = 'truncated'
            summary = 'Quarantined 2.9GB incomplete SD-card copy of 2.0.7 ISO.'
        else:
            status = 'archived'
            summary = f'Historical ISO build ({name}).'
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ('iso', ver, name, p, status, ts_utc, ts_local, ts_epoch, sz, sha, summary, None),
        )

    # 3. ISO build reports
    for p in sorted(glob.glob(os.path.join(JOS_ROOT, 'system/build/J_OS-iso-*-report.md'))):
        name = os.path.basename(p)
        ver = infer_version(name)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        txt = open(p, 'r', encoding='utf-8', errors='replace').read()
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ('iso_report', ver, name, p, 'current' if ver == '2.0.7' else 'archived',
             ts_utc, ts_local, ts_epoch, sz, sha256_file(p), f'Chroot ISO report for {ver}', txt[:8000]),
        )

    # 4. Build logs & VM console logs
    for p in sorted(glob.glob(os.path.join(JOS_ROOT, 'system/logs/*.log'))):
        name = os.path.basename(p)
        ver = infer_version(name)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        atype = 'vm_console_log' if name.startswith('vm-') else 'build_log'
        txt = open(p, 'r', encoding='utf-8', errors='replace').read()
        excerpt = txt[-6000:] if len(txt) > 6000 else txt
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (atype, ver, name, p, 'log', ts_utc, ts_local, ts_epoch, sz, sha256_file(p, limit_mb=10),
             f'Log file {name} ({sz:,} bytes)', excerpt),
        )

    # 5. Autoinstall configs
    for p in sorted(glob.glob(os.path.join(JOS_ROOT, 'system/config/*.yaml'))):
        name = os.path.basename(p)
        ver = infer_version(name)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        txt = open(p, 'r', encoding='utf-8', errors='replace').read()
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ('autoinstall_config', ver, name, p, 'current' if name == 'jos-2.0.7-autoinstall.yaml' else 'archived',
             ts_utc, ts_local, ts_epoch, sz, sha256_file(p), f'Subiquity / livefs config {name}', txt),
        )

    # 6. Desktop theme/layout snapshots
    for p in sorted(glob.glob(os.path.expanduser('~/.local/share/j-os/snapshots/*.json'))):
        name = os.path.basename(p)
        ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
        txt = open(p, 'r', encoding='utf-8', errors='replace').read()
        con.execute(
            """INSERT OR REPLACE INTO build_history
               (artifact_type, version, name, path, status, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, sha256, summary, content_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ('snapshot', None, name, p, 'archived', ts_utc, ts_local, ts_epoch, sz, sha256_file(p),
             f'J_OS desktop snapshot {name}', txt),
        )


def ingest_artifacts_and_docs(con):
    # Project markdown docs & homai notes
    doc_globs = [
        ('project_doc', os.path.join(JOS_ROOT, '*.md')),
        ('homai_note', os.path.join(JOS_ROOT, 'jonathan-desktop@j-os/src/setup/*.md')),
        ('homai_note', os.path.join(JOS_ROOT, 'system/build/*.md')),
        ('homai_note', os.path.join(JOS_ROOT, 'system/build/*/*.md')),
        ('user_upload', '/home/drrosenbum/.gemini/antigravity/brain/b62b8b21-682a-46b9-95ea-d69ebdbb7cb1/.user_uploaded/*'),
        ('vm_screenshot', '/home/drrosenbum/.gemini/antigravity/brain/b62b8b21-682a-46b9-95ea-d69ebdbb7cb1/scratch/*.png'),
        ('vm_screenshot', '/home/drrosenbum/Documents/.gemini/antigravity/brain/b62b8b21-682a-46b9-95ea-d69ebdbb7cb1/scratch/*.png'),
    ]
    for kind, pattern in doc_globs:
        for p in sorted(glob.glob(pattern)):
            if not os.path.isfile(p):
                continue
            name = os.path.basename(p)
            if name == 'README.md' and os.path.dirname(p) == JOS_ROOT:
                continue
            ts_utc, ts_local, ts_epoch, sz = mtime_timestamps(p)
            ext = os.path.splitext(name)[1].lower()
            content = None
            if ext in ('.md', '.txt', '.json', '.yaml'):
                content = open(p, 'r', encoding='utf-8', errors='replace').read()[:20000]
            con.execute(
                """INSERT OR REPLACE INTO artifacts_and_docs
                   (kind, name, path, timestamp_utc, timestamp_local, timestamp_epoch, size_bytes, mime_or_ext, content_text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (kind, name, p, ts_utc, ts_local, ts_epoch, sz, ext, content),
            )


def ingest_decisions_and_state(con):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_utc_s = now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
    now_local_s = now_utc.astimezone(LOCAL_TZ).strftime('%Y-%m-%dT%H:%M:%S-06:00')
    now_epoch = int(now_utc.timestamp())

    # Key project state entries (including explicit milestone gate!)
    iso_path = os.path.join(JOS_ROOT, 'system/iso/output/J_OS-desktop-2.0.7-amd64.iso')
    deb_path = os.path.join(JOS_ROOT, 'j-os-desktop_2.0.6_all.deb')
    iso_sha = read_report_sha(os.path.join(JOS_ROOT, 'system/build/J_OS-iso-2.0.7-report.md')) or ''
    deb_sha = sha256_file(deb_path) if os.path.isfile(deb_path) else ''

    state_rows = [
        ('project_name', 'J_OS Desktop (Ubuntu 26.04.1 LTS / GNOME Shell 50.1 / Mutter 18)', 'overview'),
        ('canonical_extension_dir', '/home/drrosenbum/J_OS/jonathan-desktop@j-os', 'paths'),
        ('mirror_extension_dir', '/home/drrosenbum/Arch/jonathan-desktop-KNOWN-GOOD-20261211-184235/jonathan-desktop@j-os', 'paths'),
        ('stable_release_tag', 'J_OS-stable-Prot01', 'release'),
        ('stable_release_dir', '/home/drrosenbum/Stable', 'release'),
        ('current_deb_version', '2.0.6', 'release'),
        ('current_deb_path', deb_path, 'release'),
        ('current_deb_sha256', deb_sha, 'release'),
        ('stale_deb_path', '/home/drrosenbum/J_OS/j-os-desktop_2.0.6_all.stale-.deb', 'release'),
        ('current_iso_version', '2.0.7', 'release'),
        ('current_iso_path', iso_path, 'release'),
        ('current_iso_sha256', iso_sha, 'release'),
        ('vm_test_command', '/home/drrosenbum/J_OS/system/scripts/06-launch-jos-vm.sh --recreate', 'testing'),
        ('release_gate_status', 'PROT01_VERIFIED_STABLE_IN_VM', 'milestone'),
        (
            'next_phase_directive',
            'J_OS-stable-Prot01 VERIFIED STABLE IN VM (2026-12-17). Packaged into ~/Stable (and J_OS-stable-Prot01.7z), build history archived to j-os-build-phase1.7z, user files archived to user.7z. Next: cleanup & live host test, then BASE/PULSE Desktop Selection (see to_do table).',
            'milestone',
        ),
        ('constraint_no_git', 'Do NOT initialize a git repository.', 'constraints'),
        ('constraint_bottom_third_blank', 'Keep bottom 1/3 of screen blank (content-height-percent = 67).', 'constraints'),
        ('constraint_keep_old_debs', 'Never delete older .deb versions (deprecate/mark stale instead).', 'constraints'),
        ('constraint_no_hardcoded_webapps', 'Fresh installs must NOT auto-assign webapp URLs; user configures dynamically via first-boot onboarding wizard.', 'constraints'),
        ('paused_workstreams', 'Waydroid/LuckRing (jonathan-desktop@j-os/src/setup/) and host Intel Wireless 3165 Bluetooth hardware failure (usb 1-8 error -71) are paused until user resumes them.', 'paused'),
        ('database_built_at_utc', now_utc_s, 'meta'),
    ]
    for k, v, cat in state_rows:
        con.execute(
            """INSERT OR REPLACE INTO project_state
               (key, value, category, updated_at_utc, updated_at_local, updated_epoch)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (k, v, cat, now_utc_s, now_local_s, now_epoch),
        )

    # Curated chronological ledger of architectural decisions & bug fixes
    decisions = [
        ('2026-12-12T04:00:00Z', 'architecture', 'layout', 'Bottom 1/3 reserved blank space',
         'User plans future layers in bottom third of screen.',
         'Set content-height-percent=67 in lib/layout.js and gschema defaults.',
         'lib/layout.js, schemas/org.gnome.shell.extensions.jonathan-desktop.gschema.xml', 'active_constraint'),
        ('2026-12-14T03:35:00Z', 'paused', 'waydroid-luckring', 'Waydroid / LuckRing & Bluetooth hardware paused',
         'Host Intel Wireless 3165 Bluetooth USB interface failing with kernel error -71.',
         'Explicitly paused by user to focus on stabilizing J_OS Desktop, .deb, and ISO.',
         'jonathan-desktop@j-os/src/setup/*', 'paused'),
        ('2026-12-14T03:58:00Z', 'bugfix', 'prefs-and-manager', 'Adw Pango markup & AdwApplicationWindow set_content fixes',
         'Unescaped & in Adw titles/subtitles and gtk_window_set_child() warning on Adw.ApplicationWindow.',
         'Escaped & as &amp; and switched manager-helper.py to win.set_content().',
         'prefs.js, manager-helper.py', 'resolved'),
        ('2026-12-14T04:24:00Z', 'bugfix', 'node-widget', 'NODE:// log appeared frozen',
         'LINE_HEIGHT=18 caused newest journal lines to clip below the visible card.',
         'Increased LINE_HEIGHT=24, 76px overhead, HH:MM:SS timestamps, 3s refresh, header WARN/ALL/ERR chip.',
         'widgets/node.js', 'resolved'),
        ('2026-12-14T22:58:00Z', 'bugfix', 'debian-packaging', 'Safe dconf profile & raw dpkg -i dependency guard',
         'Raw dpkg -i without gir1.2-vte-3.91 or premature /etc/dconf/profile/user broke GDM3 login.',
         'Added DEBIAN/preinst dependency guard and only write /etc/dconf/profile/user in postinst after non-empty dconf update.',
         'build-deb.sh', 'resolved'),
        ('2026-12-16T17:00:00Z', 'bugfix', 'iso-chroot', 'Subiquity FileExistsError on /cdrom in target squashfs',
         'Bind-mounting /cdrom left an empty /cdrom dir in squashfs upperdir; Subiquity mkdir() crashed.',
         'Removed /cdrom from upperdir and passed -e cdrom to mksquashfs.',
         'system/scripts/chroot-bake-jos.py', 'resolved'),
        ('2026-12-17T00:45:00Z', 'milestone', 'storage-recovery', 'Recovered /home from read-only SD card to NVMe',
         'SD card /dev/sda1 locked read-only after 29 ext4 write errors.',
         'Moved canonical J_OS workspace to NVMe /home/drrosenbum/J_OS, quarantined truncated 2.9GB ISO, rebuilt full 4.13GiB ISO.',
         '/home/drrosenbum/J_OS', 'resolved'),
        ('2026-12-17T01:25:00Z', 'bugfix', 'dock-filter', 'Attached webapp icon remained visible on Ubuntu Dock',
         'Ubuntu Dock pre-binds this._redisplay.bind(this) in Main.initializeDeferredWork(), bypassing _redisplay monkey-patching.',
         'Wrapped dash._appSystem with a forwarding Proxy filtering get_running() + dash._box child-added hiding; verified Google Drive hidden in VM.',
         'lib/dockFilter.js', 'resolved'),
        ('2026-12-17T01:28:00Z', 'architecture', 'onboarding-wizard', 'Dynamic first-boot browser & 2-webapp onboarding wizard',
         'User requested zero hardcoded webapp URLs and guided Chrome / Chrome Beta / site sign-in + dynamic .desktop creation.',
         'Created onboard-helper.py (/usr/bin/j-os-onboard + XDG autostart), removed Copilot/Suno templates, archived old 2.0.6 deb as stale.',
         'onboard-helper.py, extension.js, prefs.js, widgets/gearMenu.js, build-deb.sh', 'resolved'),
        ('2026-12-17T01:36:00Z', 'bugfix', 'iso-autoinstall', 'Subiquity mirror test failures & high installer overhead',
         'interactive-sections=["*"] forced GeoIP mirror test (which never passed during install) plus unnecessary server screens.',
         'Set interactive-sections=[network, storage, identity], apt.geoip=false, apt.fallback=offline-install, apt.preserve_sources_list=true, refresh-installer.update=false.',
         'system/config/jos-2.0.7-autoinstall.yaml', 'resolved'),
        ('2026-12-17T01:58:00Z', 'bugfix', 'pinned-window', 'Workspace 2 webapp failed to resize on Wayland & duplicated across workspaces',
         'Chromium SingletonSocket stamped jos-webapp-ws1 onto WS2 window; PinnedWindow missed match and relaunched.',
         'Added global OWNERS map, post-launch claim window, title/domain fallback matching, 45s relaunch cooldown, and dynamic per-device displayConfig.js.',
         'lib/pinnedWindow.js, lib/displayConfig.js, extension.js, onboard-helper.py', 'resolved'),
        ('2026-12-17T18:00:49Z', 'milestone', 'J_OS-stable-Prot01', 'First successful prototype run — J_OS-stable-Prot01',
         'VM fresh install, dynamic display resolution, onboarding wizard, WS1 & WS2 sizing, dock hiding, and zero duplicates verified.',
         'Promoted release to ~/Stable (J_OS-stable-Prot01) with ISO, deb, clean j_os_history.db, extension source, and build scripts.',
         '/home/drrosenbum/Stable', 'resolved'),
    ]
    con.execute('DELETE FROM decisions_and_fixes')
    for ts_u, cat, comp, title, root, res, files, st in decisions:
        tu, tl, te = parse_iso_ts(ts_u)
        con.execute(
            """INSERT INTO decisions_and_fixes
               (timestamp_utc, timestamp_local, timestamp_epoch, category, component, title, root_cause, resolution, files_affected, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (tu, tl, te, cat, comp, title, root, res, files, st),
        )

    # Next steps / handoff roadmap
    steps = [
        (1, 'verification', 'Run final VM install test of rebuilt J_OS 2.0.7 ISO',
         'Run /home/drrosenbum/J_OS/system/scripts/06-launch-jos-vm.sh --recreate. Verify streamlined installer (Network->Storage->Identity, no mirror block), first-boot onboarding wizard, Workspace 1 & Workspace 2 both sizing cleanly into the center frame, and both dock icons hidden.',
         'Current active test gate', 'in_progress'),
        (2, 'cleanup', 'Project & filesystem cleanup (ONLY if VM build is stable)',
         'If this 2.0.7 ISO + 2.0.6 deb build proves stable in VM testing: audit and clean temporary scratch files, quarantine/archive obsolete ISO experiments (while KEEPING older .deb versions per policy), verify canonical /home/drrosenbum/J_OS vs mirror consistency, and remove stale VM images/caches no longer needed.',
         'IF current J_OS 2.0.7 ISO build is confirmed stable in VM', 'ready_when_vm_passes'),
        (3, 'host_live_test', 'Live test on the host machine',
         'Once cleanup is complete and VM stability is confirmed, install and live-test the verified j-os-desktop_2.0.6_all.deb / J_OS setup directly on the host machine (verifying Workspace 1 & 2 sizing, Ubuntu Dock hiding, onboarding wizard --force, NODE:// logs, vitals, and theme/snapshots).',
         'IF current build is stable and cleanup is complete', 'ready_when_vm_passes'),
        (4, 'phase_2_desktop_switcher_and_pulse', 'Build Desktop Selection switcher (BASE / PULSE / 3 / 4) and PULSE News Desktop',
         'Implement bottom-left symmetric Desktop Selection frame (|BASE| |2| |3| |4| <-> |1| |PULSE| |3| |4|, with 3 & 4 temporarily linking to Base) plus PULSE Desktop GUI bootstrap (ZIP code -> Country/State/Local news on Workspaces 1-3 + 5 user-chosen topic tabs on Workspace 4). Full verbatim spec stored in to_do table (slug=desktop-selection-and-pulse-desktop).',
         'After BASE Prot01 VM test passes, cleanup completes, and host live test succeeds', 'queued_next_phase'),
        (5, 'future_deferred', 'Resume paused hardware / expansion workstreams (only when user requests)',
         'Waydroid / LuckRing integration and Intel Wireless 3165 Bluetooth hardware troubleshooting.',
         'Wait for explicit user go-ahead', 'deferred'),
    ]
    con.execute('DELETE FROM next_steps')
    for prio, phase, title, details, gate, st in steps:
        con.execute(
            """INSERT INTO next_steps (priority, phase, title, details, gate_condition, status, created_at_utc)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (prio, phase, title, details, gate, st, now_utc_s),
        )

    pulse_spec_doc = """Desktop Selection:
LOCATION: bottom left corner in symettry to the widgets above it. 
Layout: should have four 'desktop' selection buttons. The buttons should be in the same theme as  the rest and should be contained in a frame that is symetric to the above widgets. 
It should appear like this when base desktop is selected
|BASE| |2| |3| |4|
but when on Pulse Desktop:
|1| |PULSE| |3| |4| 

all static and keeping symetry fpr clean visual aesthetics.

Desktop Ideas: 
The first currently built layout on the J_OS Desktop should be labeled "Base" the second should be "Pulse" and for the time being make the 3rd and 4th desktop buttons link to the Base desktop layout
 
"BASE" desktop:
currenly in development near first stable Prot01 version.

"PULSE" Desktop
should be news related it should ask the user in this specific desktop bootstrap for the users zip code e.g. 65793=willow springs missouri united states.......so the three first workspaces should have first The country (usa) headlines and then state (missouri) news on the second workspace and then workspace three should show local news. The bootstrap should have a gui for the setup of this desktop and for the fourth worksapce the bootstrap should provide five input areas for the user to input a set of topics and that webapp should then show those topics of new listed in five different tabs (1 per topic)"""

    tu, tl, te = parse_iso_ts('2026-12-17T17:39:45Z')
    con.execute(
        """INSERT OR REPLACE INTO to_do
           (slug, priority, phase, title, spec_document, status, timestamp_utc, timestamp_local, timestamp_epoch)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            'desktop-selection-and-pulse-desktop',
            1,
            'next_feature_after_base_prot01',
            'Desktop Selection Frame (|BASE| |2| |3| |4| / |1| |PULSE| |3| |4|) & PULSE News Desktop (ZIP + 5-Topic Tabs)',
            pulse_spec_doc,
            'queued_next_phase',
            tu,
            tl,
            te,
        ),
    )


def rebuild_fts(con):
    con.execute("INSERT INTO chat_history_fts(chat_history_fts) VALUES('rebuild')")


def main():
    # Update in-place so ai-help's synced ai_chat_history/project_history and any
    # additional SQL-inserted to_do rows are preserved across refreshes.
    con = sqlite3.connect(DB_PATH)
    try:
        init_schema(con)
        for tbl in ('conversations', 'chat_history', 'build_history', 'artifacts_and_docs'):
            con.execute(f'DELETE FROM {tbl}')
        ingest_chats(con)
        ingest_builds(con)
        ingest_artifacts_and_docs(con)
        ingest_decisions_and_state(con)
        rebuild_fts(con)
        con.commit()

        # Integrity & summary counts
        integ = con.execute('PRAGMA integrity_check').fetchone()[0]
        assert integ == 'ok', f'SQLite integrity_check failed: {integ}'
        print(f'Database built cleanly: {DB_PATH} ({os.path.getsize(DB_PATH):,} bytes)')
        for tbl in ('conversations', 'chat_history', 'build_history', 'decisions_and_fixes', 'artifacts_and_docs', 'project_state', 'next_steps', 'to_do'):
            cnt = con.execute(f'SELECT COUNT(*) FROM {tbl}').fetchone()[0]
            print(f'  {tbl:22s}: {cnt} rows')
        ts_min, ts_max = con.execute('SELECT MIN(timestamp_utc), MAX(timestamp_utc) FROM chat_history').fetchone()
        print(f'  chat_history range    : {ts_min} -> {ts_max}')
    finally:
        con.close()


if __name__ == '__main__':
    main()
