// Pure per-user persistence & data model for J_OS BASE Workspace 4 Desktop Application Groups.
//
// Storage path: $XDG_DATA_HOME/j-os/ws4-app-groups.json (typically ~/.local/share/j-os/ws4-app-groups.json)
//
// Invariants:
//   - NEVER reads or modifies GNOME's `org.gnome.desktop.app-folders`.
//   - NEVER deletes, moves, or modifies any `.desktop` file on disk.
//   - Zero hardcoded home paths or monitor resolutions.
//   - Pure GLib/Gio module (zero GNOME Shell UI imports) so it can be unit-tested standalone.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

export const STORE_FORMAT_VERSION = 1;
export const TILE_WIDTH = 96;
export const TILE_HEIGHT = 112;
const EDGE_PAD = 18;
const TOP_BAR_CLEARANCE = 56; // Leave room for compact "+ New Group" pill at top-right

export function defaultStorePath() {
    return GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'ws4-app-groups.json']);
}

export function parseDroppedUriList(rawText) {
    if (!rawText) return [];
    const seen = new Set();
    const paths = [];
    for (const rawLine of String(rawText).split(/\r?\n/)) {
        // DING's x-special/gnome-icon-list appends "\rX:Y:W:H" on the same line
        const line = rawLine.split('\r')[0].trim();
        if (!line || line.startsWith('#')) continue;
        if (!line.toLowerCase().startsWith('file://')) continue;
        try {
            const path = Gio.File.new_for_uri(line).get_path();
            if (!path || seen.has(path)) continue;
            if (!GLib.file_test(path, GLib.FileTest.EXISTS)) continue;
            seen.add(path);
            paths.push(path);
        } catch (_) { /* ignore malformed URI */ }
    }
    return paths;
}

export function appRefFromLocalPath(path) {
    const clean = String(path ?? '').trim();
    if (!clean || !GLib.file_test(clean, GLib.FileTest.EXISTS))
        return null;
    const base = GLib.path_get_basename(clean);
    return {
        key: clean,
        desktopId: base,
        desktopPath: clean,
    };
}

export function normalizeAppRef(raw) {
    if (!raw) return null;
    if (typeof raw === 'string') {
        const s = raw.trim();
        if (!s) return null;
        return {
            key: s,
            desktopId: s.includes('/') ? GLib.path_get_basename(s) : s,
            desktopPath: s.includes('/') ? s : '',
        };
    }
    const desktopPath = String(raw.desktopPath ?? '').trim();
    const desktopId = String(raw.desktopId ?? (desktopPath ? GLib.path_get_basename(desktopPath) : '')).trim();
    const key = String(raw.key ?? (desktopPath || desktopId)).trim();
    if (!key) return null;
    return {key, desktopId, desktopPath};
}

export function clampGroupPosition(x, y, workArea, tileW = TILE_WIDTH, tileH = TILE_HEIGHT) {
    if (!workArea || workArea.width < tileW || workArea.height < tileH) {
        return {
            x: Math.max(0, Math.round(Number(x) || 0)),
            y: Math.max(0, Math.round(Number(y) || 0)),
        };
    }
    const minX = workArea.x + EDGE_PAD;
    const maxX = Math.max(minX, workArea.x + workArea.width - tileW - EDGE_PAD);
    const minY = workArea.y + EDGE_PAD;
    const maxY = Math.max(minY, workArea.y + workArea.height - tileH - EDGE_PAD);
    const nx = Number.isFinite(Number(x)) ? Number(x) : maxX;
    const ny = Number.isFinite(Number(y)) ? Number(y) : minY + TOP_BAR_CLEARANCE;
    return {
        x: Math.round(Math.max(minX, Math.min(maxX, nx))),
        y: Math.round(Math.max(minY, Math.min(maxY, ny))),
    };
}

/**
 * Pick a neat non-overlapping default slot along the right side of the BASE WS4
 * work area (away from Ubuntu DING's default left-side desktop icon columns).
 */
export function pickDefaultSlot(existingGroups, workArea) {
    const wa = workArea ?? {x: 0, y: 32, width: 1280, height: 720};
    const colStep = TILE_WIDTH + 16;
    const rowStep = TILE_HEIGHT + 14;
    const startX = wa.x + wa.width - TILE_WIDTH - EDGE_PAD;
    const startY = wa.y + TOP_BAR_CLEARANCE;
    const maxRows = Math.max(1, Math.floor((wa.height - TOP_BAR_CLEARANCE - EDGE_PAD) / rowStep));
    const maxCols = Math.max(1, Math.floor((wa.width - EDGE_PAD * 2) / colStep));

    for (let col = 0; col < maxCols; col++) {
        for (let row = 0; row < maxRows; row++) {
            const cx = startX - col * colStep;
            const cy = startY + row * rowStep;
            const overlaps = (existingGroups ?? []).some(g =>
                Math.abs((g.x ?? 0) - cx) < TILE_WIDTH * 0.75 &&
                Math.abs((g.y ?? 0) - cy) < TILE_HEIGHT * 0.75
            );
            if (!overlaps)
                return clampGroupPosition(cx, cy, wa);
        }
    }
    return clampGroupPosition(startX, startY, wa);
}

export class AppGroupsStore {
    /**
     * @param {string} [storePath] optional override path (used by tests)
     * @param {string} [desktopDir] optional override ~/Desktop path (used by tests)
     */
    constructor(storePath = null, desktopDir = null) {
        this._path = storePath || defaultStorePath();
        this._desktopDir = desktopDir || GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP) || '';
        this._groups = [];
        this._managedHidden = [];
        this.load();
    }

    get path() {
        return this._path;
    }

    getGroups() {
        return this._groups.map(g => ({
            ...g,
            apps: g.apps.map(a => ({...a})),
        }));
    }

    getGroup(groupId) {
        const g = this._groups.find(x => x.id === groupId);
        return g ? {...g, apps: g.apps.map(a => ({...a}))} : null;
    }

    load() {
        this._groups = [];
        this._managedHidden = [];
        try {
            if (!GLib.file_test(this._path, GLib.FileTest.IS_REGULAR))
                return this.getGroups();
            const [ok, bytes] = GLib.file_get_contents(this._path);
            if (!ok) return this.getGroups();
            const doc = JSON.parse(new TextDecoder().decode(bytes));
            if (Array.isArray(doc?.managedHidden)) {
                this._managedHidden = [...new Set(
                    doc.managedHidden.map(x => String(x ?? '').trim()).filter(Boolean)
                )];
            }
            const rawList = Array.isArray(doc?.groups) ? doc.groups : [];
            const seenIds = new Set();
            for (const item of rawList) {
                if (!item || typeof item !== 'object') continue;
                const id = String(item.id || '').trim() || this._genId();
                if (seenIds.has(id)) continue;
                seenIds.add(id);
                const name = String(item.name || '').trim() || 'App Group';
                const seenKeys = new Set();
                const apps = [];
                for (const rawApp of Array.isArray(item.apps) ? item.apps : []) {
                    const norm = normalizeAppRef(rawApp);
                    if (norm && !seenKeys.has(norm.key)) {
                        seenKeys.add(norm.key);
                        apps.push(norm);
                    }
                }
                this._groups.push({
                    id,
                    name,
                    x: Number.isFinite(Number(item.x)) ? Math.round(Number(item.x)) : null,
                    y: Number.isFinite(Number(item.y)) ? Math.round(Number(item.y)) : null,
                    apps,
                });
            }
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to load ws4-app-groups.json: ${e.message}`);
        }
        return this.getGroups();
    }

    save() {
        try {
            const parent = GLib.path_get_dirname(this._path);
            GLib.mkdir_with_parents(parent, 0o755);
            const payload = JSON.stringify({
                formatVersion: STORE_FORMAT_VERSION,
                scope: 'base-workspace-4',
                updatedAt: GLib.DateTime.new_now_local()?.format_iso8601() ?? '',
                managedHidden: this._managedHidden,
                groups: this._groups,
            }, null, 2) + '\n';
            const tmpPath = `${this._path}.tmp`;
            GLib.file_set_contents(tmpPath, payload);
            const src = Gio.File.new_for_path(tmpPath);
            const dst = Gio.File.new_for_path(this._path);
            src.move(dst, Gio.FileCopyFlags.OVERWRITE, null, null);
            return true;
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to save ws4-app-groups.json: ${e.message}`);
            return false;
        }
    }

    _genId() {
        const rand = Math.floor(Math.random() * 0xffffff).toString(16).padStart(6, '0');
        return `grp-${Date.now().toString(36)}-${rand}`;
    }

    createGroup(name, workArea = null, pos = null) {
        const cleanName = String(name ?? '').trim() || `Group ${this._groups.length + 1}`;
        const slot = pos
            ? clampGroupPosition(pos.x, pos.y, workArea)
            : pickDefaultSlot(this._groups, workArea);
        const rec = {
            id: this._genId(),
            name: cleanName,
            x: slot.x,
            y: slot.y,
            apps: [],
        };
        this._groups.push(rec);
        this.save();
        return {...rec, apps: []};
    }

    renameGroup(groupId, newName) {
        const clean = String(newName ?? '').trim();
        if (!clean) return false;
        const g = this._groups.find(x => x.id === groupId);
        if (!g) return false;
        g.name = clean;
        this.save();
        return true;
    }

    deleteGroup(groupId) {
        const idx = this._groups.findIndex(x => x.id === groupId);
        if (idx === -1) return false;
        // Deletes only the group record; never touches any .desktop file or installed app.
        this._groups.splice(idx, 1);
        this.save();
        return true;
    }

    setGroupPosition(groupId, x, y, workArea = null) {
        const g = this._groups.find(x => x.id === groupId);
        if (!g) return false;
        const p = clampGroupPosition(x, y, workArea);
        g.x = p.x;
        g.y = p.y;
        this.save();
        return true;
    }

    autoArrange(workArea) {
        const arranged = [];
        for (const g of this._groups) {
            const p = pickDefaultSlot(arranged, workArea);
            g.x = p.x;
            g.y = p.y;
            arranged.push(g);
        }
        this.save();
    }

    addApp(groupId, rawAppRef) {
        const g = this._groups.find(x => x.id === groupId);
        const norm = normalizeAppRef(rawAppRef);
        if (!g || !norm) return false;
        if (g.apps.some(a => a.key === norm.key))
            return false;
        g.apps.push(norm);
        this.save();
        return true;
    }

    removeApp(groupId, appKey) {
        const g = this._groups.find(x => x.id === groupId);
        if (!g) return false;
        const idx = g.apps.findIndex(a => a.key === appKey);
        if (idx === -1) return false;
        g.apps.splice(idx, 1);
        this.save();
        return true;
    }

    moveApp(fromGroupId, toGroupId, appKey) {
        if (fromGroupId === toGroupId) return false;
        const src = this._groups.find(x => x.id === fromGroupId);
        const dst = this._groups.find(x => x.id === toGroupId);
        if (!src || !dst) return false;
        const idx = src.apps.findIndex(a => a.key === appKey);
        if (idx === -1) return false;
        const [item] = src.apps.splice(idx, 1);
        if (!dst.apps.some(a => a.key === item.key))
            dst.apps.push(item);
        this.save();
        return true;
    }

    reorderApp(groupId, fromIndex, toIndex) {
        const g = this._groups.find(x => x.id === groupId);
        if (!g) return false;
        if (fromIndex < 0 || fromIndex >= g.apps.length || toIndex < 0 || toIndex >= g.apps.length)
            return false;
        if (fromIndex === toIndex) return false;
        const [item] = g.apps.splice(fromIndex, 1);
        g.apps.splice(toIndex, 0, item);
        this.save();
        return true;
    }

    /**
     * Compute which `~/Desktop/*.desktop` filenames are currently assigned to at
     * least one group, so DING hides their standalone duplicates without deleting,
     * moving, or modifying any `.desktop` launcher file.
     */
    computeGroupedDesktopBasenames() {
        const deskDir = this._desktopDir;
        if (!deskDir || !GLib.file_test(deskDir, GLib.FileTest.IS_DIR))
            return [];
        const normDesk = deskDir.replace(/\/+$/, '');
        const names = new Set();
        for (const g of this._groups) {
            for (const app of g.apps) {
                if (app.desktopPath) {
                    const parent = GLib.path_get_dirname(app.desktopPath).replace(/\/+$/, '');
                    if (parent === normDesk && GLib.file_test(app.desktopPath, GLib.FileTest.EXISTS)) {
                        names.add(GLib.path_get_basename(app.desktopPath));
                        continue;
                    }
                }
                if (app.desktopId && !app.desktopId.includes('/')) {
                    const candidate = GLib.build_filenamev([normDesk, app.desktopId]);
                    if (GLib.file_test(candidate, GLib.FileTest.EXISTS))
                        names.add(app.desktopId);
                }
            }
        }
        return [...names].sort();
    }

    /**
     * Synchronize `~/Desktop/.hidden` (native freedesktop/GIO/DING visibility list)
     * non-destructively:
     *  - Preserves all pre-existing user entries in `~/Desktop/.hidden`.
     *  - Hides ONLY `.desktop` files belonging to active groups when `hideGrouped=true`.
     *  - Restores standalone desktop icons immediately when ungrouped, group deleted,
     *    or feature disabled (`hideGrouped=false`).
     *  - NEVER deletes, moves, or modifies any `.desktop` launcher file.
     */
    syncHiddenDesktopIcons(hideGrouped = true) {
        const deskDir = this._desktopDir;
        if (!deskDir || !GLib.file_test(deskDir, GLib.FileTest.IS_DIR))
            return false;

        const hiddenPath = GLib.build_filenamev([deskDir, '.hidden']);
        const prevManaged = new Set(this._managedHidden);
        const nextManaged = hideGrouped ? this.computeGroupedDesktopBasenames() : [];

        // Read existing lines, keeping any user-authored entries that J_OS does not manage
        let existingLines = [];
        const existedBefore = GLib.file_test(hiddenPath, GLib.FileTest.IS_REGULAR);
        if (existedBefore) {
            try {
                const [ok, bytes] = GLib.file_get_contents(hiddenPath);
                if (ok) {
                    existingLines = new TextDecoder().decode(bytes)
                        .split(/\r?\n/)
                        .map(l => l.trim())
                        .filter(Boolean);
                }
            } catch (_) {
                existingLines = [];
            }
        }

        const preservedUserLines = existingLines.filter(l => !prevManaged.has(l));
        const finalSet = new Set(preservedUserLines);
        for (const name of nextManaged)
            finalSet.add(name);
        const finalLines = [...finalSet];

        const changedList =
            finalLines.length !== existingLines.length ||
            finalLines.some((l, i) => l !== existingLines[i]);
        const managedChanged =
            nextManaged.length !== this._managedHidden.length ||
            nextManaged.some((l, i) => l !== this._managedHidden[i]);

        try {
            let diskChanged = false;
            if (finalLines.length === 0) {
                if (existedBefore) {
                    try { GLib.unlink(hiddenPath); diskChanged = true; } catch (_) {}
                }
            } else if (changedList || !existedBefore) {
                const tmpPath = `${hiddenPath}.jos.tmp`;
                GLib.file_set_contents(tmpPath, finalLines.join('\n') + '\n');
                const src = Gio.File.new_for_path(tmpPath);
                const dst = Gio.File.new_for_path(hiddenPath);
                src.move(dst, Gio.FileCopyFlags.OVERWRITE, null, null);
                diskChanged = true;
            }
            this._managedHidden = nextManaged;
            if (managedChanged)
                this.save();
            return diskChanged;
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to sync ~/Desktop/.hidden: ${e.message}`);
            return false;
        }
    }
}
