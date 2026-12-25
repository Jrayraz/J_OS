// J_OS Desktop snapshot manager (save, load, list, backup, delete, reset).
// Snapshots live in ~/.local/share/j-os/snapshots/<name>.json
// Backups live in   ~/.local/share/j-os/snapshot-backups/<name>-<ts>.json

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const DOCK_SCHEMA = 'org.gnome.shell.extensions.dash-to-dock';
const WM_SCHEMA = 'org.gnome.desktop.wm.preferences';
const MUTTER_SCHEMA = 'org.gnome.mutter';

export function snapshotsDir() {
    const dir = GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'snapshots']);
    GLib.mkdir_with_parents(dir, 0o755);
    return dir;
}

export function backupsDir() {
    const dir = GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'snapshot-backups']);
    GLib.mkdir_with_parents(dir, 0o755);
    return dir;
}

export function sanitizeName(name) {
    return String(name ?? '')
        .trim()
        .replace(/[^a-zA-Z0-9._ -]+/g, '_')
        .replace(/\s+/g, '-')
        .replace(/^\.+/, '')
        .slice(0, 64);
}

function getOptionalSettings(schemaId) {
    const source = Gio.SettingsSchemaSource.get_default();
    const schema = source?.lookup(schemaId, true);
    return schema ? new Gio.Settings({settings_schema: schema}) : null;
}

function readJson(path) {
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        return ok ? JSON.parse(new TextDecoder().decode(bytes)) : null;
    } catch (_) {
        return null;
    }
}

function writeJsonAtomic(path, data) {
    const tmp = `${path}.tmp`;
    GLib.file_set_contents(tmp, `${JSON.stringify(data, null, 2)}\n`);
    Gio.File.new_for_path(tmp).move(Gio.File.new_for_path(path), Gio.FileCopyFlags.OVERWRITE, null, null);
}

export function listSnapshots() {
    const dir = snapshotsDir();
    const out = [];
    try {
        const en = Gio.File.new_for_path(dir).enumerate_children(
            'standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = en.next_file(null))) {
            const fname = info.get_name();
            if (!fname.endsWith('.json')) continue;
            const full = GLib.build_filenamev([dir, fname]);
            const doc = readJson(full);
            if (!doc) continue;
            out.push({
                name: doc.name || fname.slice(0, -5),
                file: fname,
                path: full,
                savedAt: doc.savedAt || '',
            });
        }
        en.close(null);
    } catch (_) { /* ignore */ }
    out.sort((a, b) => (b.savedAt || '').localeCompare(a.savedAt || '') || a.name.localeCompare(b.name));
    return out;
}

export function saveSnapshot(settings, rawName) {
    const stamp = GLib.DateTime.new_now_local().format('%Y%m%d-%H%M%S');
    const safe = sanitizeName(rawName) || `snapshot-${stamp}`;
    const extValues = {};
    const schema = settings.settings_schema;
    for (const key of schema.list_keys()) {
        extValues[key] = settings.get_value(key).recursiveUnpack();
    }

    const dockSettings = getOptionalSettings(DOCK_SCHEMA);
    const wmSettings = getOptionalSettings(WM_SCHEMA);
    const mutterSettings = getOptionalSettings(MUTTER_SCHEMA);

    const payload = {
        formatVersion: 1,
        name: safe,
        savedAt: GLib.DateTime.new_now_local().format_iso8601(),
        extension: extValues,
        dock: dockSettings ? {
            'dock-position': dockSettings.get_string('dock-position'),
            'dock-fixed': dockSettings.get_boolean('dock-fixed'),
            'extend-height': dockSettings.get_boolean('extend-height'),
            'dash-max-icon-size': dockSettings.get_int('dash-max-icon-size'),
        } : null,
        workspaces: {
            'num-workspaces': wmSettings?.get_int('num-workspaces') ?? 4,
            'dynamic-workspaces': mutterSettings?.get_boolean('dynamic-workspaces') ?? false,
        },
    };

    const path = GLib.build_filenamev([snapshotsDir(), `${safe}.json`]);
    writeJsonAtomic(path, payload);
    return {name: safe, path};
}

function safeSnapshotFilename(nameOrFile) {
    const raw = String(nameOrFile ?? '').trim();
    const stem = raw.endsWith('.json') ? raw.slice(0, -5) : raw;
    const clean = sanitizeName(GLib.path_get_basename(stem));
    if (!clean)
        throw new Error('Invalid snapshot name');
    return `${clean}.json`;
}

export function loadSnapshot(settings, nameOrFile) {
    const fname = safeSnapshotFilename(nameOrFile);
    const path = GLib.build_filenamev([snapshotsDir(), fname]);
    const doc = readJson(path);
    if (!doc || !doc.extension) return false;

    const schema = settings.settings_schema;
    const validKeys = new Set(schema.list_keys());
    // Batch all key updates atomically via delay()/apply() to avoid 40 cascading rebuilds.
    const entries = Object.entries(doc.extension).sort(([a], [b]) =>
        (a === 'master-enabled') - (b === 'master-enabled'));
    settings.delay();
    try {
        for (const [key, val] of entries) {
            if (!validKeys.has(key)) continue;
            const typeStr = schema.get_key(key).get_value_type().dup_string();
            try {
                if (typeStr === 'b') settings.set_boolean(key, Boolean(val));
                else if (typeStr === 'i') {
                    const num = Math.trunc(Number(val));
                    if (Number.isFinite(num)) settings.set_int(key, num);
                } else if (typeStr === 's') settings.set_string(key, String(val));
            } catch (e) {
                console.error(`[JonathanDesktop] snapshot restore key ${key}: ${e.message}`);
            }
        }
    } finally {
        settings.apply();
    }

    if (doc.dock) {
        const dockSettings = getOptionalSettings(DOCK_SCHEMA);
        if (dockSettings) {
            try {
                if (typeof doc.dock['dock-position'] === 'string')
                    dockSettings.set_string('dock-position', doc.dock['dock-position']);
                if (typeof doc.dock['dock-fixed'] === 'boolean')
                    dockSettings.set_boolean('dock-fixed', doc.dock['dock-fixed']);
                if (typeof doc.dock['extend-height'] === 'boolean')
                    dockSettings.set_boolean('extend-height', doc.dock['extend-height']);
                if (Number.isFinite(doc.dock['dash-max-icon-size']))
                    dockSettings.set_int('dash-max-icon-size', Math.trunc(doc.dock['dash-max-icon-size']));
            } catch (_) { /* ignore */ }
        }
    }
    if (doc.workspaces) {
        const wmSettings = getOptionalSettings(WM_SCHEMA);
        const mutterSettings = getOptionalSettings(MUTTER_SCHEMA);
        try {
            if (mutterSettings && typeof doc.workspaces['dynamic-workspaces'] === 'boolean')
                mutterSettings.set_boolean('dynamic-workspaces', doc.workspaces['dynamic-workspaces']);
            if (wmSettings && Number.isFinite(doc.workspaces['num-workspaces']))
                wmSettings.set_int('num-workspaces', Math.trunc(doc.workspaces['num-workspaces']));
        } catch (_) { /* ignore */ }
    }
    return true;
}

export function backupSnapshot(nameOrFile) {
    const fname = safeSnapshotFilename(nameOrFile);
    const base = fname.slice(0, -5);
    const src = GLib.build_filenamev([snapshotsDir(), fname]);
    const stamp = GLib.DateTime.new_now_local().format('%Y%m%d-%H%M%S');
    const dst = GLib.build_filenamev([backupsDir(), `${base}-${stamp}.json`]);
    Gio.File.new_for_path(src).copy(Gio.File.new_for_path(dst), Gio.FileCopyFlags.OVERWRITE, null, null);
    return dst;
}

export function deleteSnapshot(nameOrFile) {
    const fname = safeSnapshotFilename(nameOrFile);
    const path = GLib.build_filenamev([snapshotsDir(), fname]);
    return Gio.File.new_for_path(path).delete(null);
}

export function resetDesktop(settings) {
    const schema = settings.settings_schema;
    settings.delay();
    try {
        for (const key of schema.list_keys()) {
            settings.reset(key);
        }
    } finally {
        settings.apply();
    }
}
