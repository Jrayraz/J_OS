// Media-guarded cgroup v2 resource lifecycle manager for J_OS webapps & Chrome.
//
// - Uses live unfrozen kernel `memory.reclaim` (via `j-os-resource-ctl reclaim`)
//   so returning to BASE WS1 / WS2 / WS3 resumes the exact DOM, scroll position,
//   and unsent text with zero page reload and zero frozen-process deadlocks.
// - Tracks per-slot state (`active` | `pending` | `reclaimed` | `mediaProtected`)
//   so switching between unrelated workspaces never starves pending grace timers
//   or thrashes already-reclaimed cgroups, and never reclaims a cgroup shared
//   with an active slot.
// - Periodically re-sweeps media-protected background slots so once music/calls
//   stop, lingering PULSE windows close (even if memory reclaim is off) and
//   inactive BASE slots reclaim automatically.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const CTL_BIN = '/usr/bin/j-os-resource-ctl';
const EXIT_MEDIA_ACTIVE = 10;

const ALLOWED_SCOPE_PREFIXES = [
    'jos-webapp-',
    'jos-chrome-',
    'jos-pulse-',
    'app-com.google.Chrome',
    'app-org.chromium.Chromium',
    'app-com.microsoft.Edge',
    'app-gnome-google\\x2dchrome',
    'app-gnome-microsoft\\x2dedge',
    'app-gnome-jos\\x2d',
];

function readCgroupDirForPid(pid) {
    if (!pid || pid <= 0) return null;
    try {
        const [ok, bytes] = GLib.file_get_contents(`/proc/${pid}/cgroup`);
        if (!ok) return null;
        const text = new TextDecoder().decode(bytes);
        for (const line of text.split('\n')) {
            const idx = line.indexOf('::');
            if (idx === -1) continue;
            const rel = line.slice(idx + 2).trim();
            if (!rel) continue;
            const full = `/sys/fs/cgroup${rel}`;
            const base = GLib.path_get_basename(full);
            if (!base.endsWith('.scope')) return null;
            if (!ALLOWED_SCOPE_PREFIXES.some(pfx => base.startsWith(pfx))) return null;
            return full;
        }
    } catch (_) { /* process exited */ }
    return null;
}

export function getWindowCgroupDir(win) {
    if (!win) return null;
    try {
        const pid = win.get_pid?.() ?? 0;
        return readCgroupDirForPid(pid);
    } catch (_) {
        return null;
    }
}

export class ResourceLifecycleManager {
    /**
     * @param {object} opts
     * @param {() => boolean} opts.isFreezeEnabled
     * @param {() => number} opts.getGraceSeconds
     * @param {() => Array<{id: string, active: boolean, win: Meta.Window|null, onSilentClose?: () => void}>} opts.getSlots
     */
    constructor({isFreezeEnabled, getGraceSeconds, getSlots}) {
        this._isFreezeEnabled = isFreezeEnabled;
        this._getGraceSeconds = getGraceSeconds;
        this._getSlots = getSlots;
        this._destroyed = false;

        this._tokenDir = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'j-os-lifecycle']);
        try { GLib.mkdir_with_parents(this._tokenDir, 0o700); } catch (_) {}

        this._timers = new Map();      // slotId -> GLib source id
        this._slotStates = new Map();  // slotId -> 'active' | 'pending' | 'reclaimed' | 'mediaProtected'
        this._slotTokens = new Map();  // slotId -> latest token string
        this._trackedCgroups = new Set();
        this._mediaProtected = new Set(); // slotIds skipped due to active media
        this._gen = 0;

        // One-time startup safety migration sweep: ensure no legacy frozen scopes remain
        try {
            Gio.Subprocess.new([CTL_BIN, 'unfreeze-all'], Gio.SubprocessFlags.NONE);
        } catch (_) { /* ignore */ }

        // Periodic sweep re-checks background slots that were skipped because media
        // was playing; once audio/video stops, they are automatically closed/reclaimed.
        this._sweepId = GLib.timeout_add_seconds(GLib.PRIORITY_LOW, 15, () => {
            if (this._destroyed) return GLib.SOURCE_REMOVE;
            if (this._mediaProtected.size > 0)
                this._sweepMediaProtected();
            return GLib.SOURCE_CONTINUE;
        });
    }

    _tokenFile(slotId) {
        return GLib.build_filenamev([this._tokenDir, `${slotId}.tok`]);
    }

    _writeToken(slotId, value) {
        const tok = String(value);
        this._slotTokens.set(slotId, tok);
        try {
            GLib.file_set_contents(this._tokenFile(slotId), tok);
        } catch (_) { /* ignore */ }
    }

    _cancelTimer(slotId) {
        const id = this._timers.get(slotId);
        if (id) {
            GLib.source_remove(id);
            this._timers.delete(slotId);
        }
    }

    /**
     * Mark a slot active, cancel any pending reclaim timer, and abort any in-flight
     * reclaim subprocess via token invalidation (no redundant cgroup.freeze write).
     */
    wakeSlot(slotId, win) {
        if (this._destroyed) return;
        this._cancelTimer(slotId);
        this._mediaProtected.delete(slotId);
        this._slotStates.set(slotId, 'active');
        this._writeToken(slotId, `active-${++this._gen}`);

        const cg = getWindowCgroupDir(win);
        if (cg)
            this._trackedCgroups.add(cg);
    }

    /**
     * Reconcile all slots against current active desktop + active workspace.
     * - Active slots wake immediately.
     * - Inactive slots only schedule reclaim once (no timer starvation on unrelated
     *   workspace switches and no repeated re-reclaim thrashing).
     * - Never schedules reclaim on a cgroup shared with any currently active slot.
     */
    sync(immediateDesktopSwitch = false) {
        if (this._destroyed) return;
        const slots = this._getSlots?.() ?? [];
        const freezeEnabled = Boolean(this._isFreezeEnabled?.());
        const graceMs = immediateDesktopSwitch
            ? 800
            : Math.max(2, Number(this._getGraceSeconds?.() ?? 8)) * 1000;

        // Pass 1: wake active slots & collect active cgroups so shared scopes are never reclaimed
        const activeCgroups = new Set();
        for (const slot of slots) {
            if (slot.active) {
                this.wakeSlot(slot.id, slot.win);
                const cg = getWindowCgroupDir(slot.win);
                if (cg) activeCgroups.add(cg);
            }
        }

        // Pass 2: schedule inactive slots cleanly without resetting already-pending/reclaimed state
        for (const slot of slots) {
            if (slot.active) continue;
            if (!freezeEnabled || !slot.win) {
                // Feature disabled or window closed: clear pending reclaim (keep lingering PULSE onSilentClose!)
                this._cancelTimer(slot.id);
                if (!slot.onSilentClose)
                    this._mediaProtected.delete(slot.id);
                if (this._slotStates.get(slot.id) !== 'active')
                    this._slotStates.set(slot.id, 'active');
                this._writeToken(slot.id, `idle-${++this._gen}`);
                continue;
            }
            // Lingering PULSE slots with onSilentClose are handled by checkWindowMediaAndAct / sweep
            if (slot.onSilentClose)
                continue;

            const cg = getWindowCgroupDir(slot.win);
            if (!cg || activeCgroups.has(cg)) {
                this._cancelTimer(slot.id);
                continue;
            }

            const prevState = this._slotStates.get(slot.id) ?? 'active';
            if (prevState === 'reclaimed' || prevState === 'mediaProtected')
                continue;
            if (prevState === 'pending' && this._timers.has(slot.id)) {
                // Only shorten an existing long timer when doing an immediate desktop switch
                if (!immediateDesktopSwitch)
                    continue;
            }
            this._scheduleReclaim(slot.id, cg, graceMs);
        }
    }

    _scheduleReclaim(slotId, cg, delayMs) {
        this._cancelTimer(slotId);
        if (!cg) return;
        this._trackedCgroups.add(cg);
        this._slotStates.set(slotId, 'pending');

        const token = `reclaim-${++this._gen}`;
        this._writeToken(slotId, token);

        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._timers.delete(slotId);
            if (this._destroyed || !this._isFreezeEnabled?.() || this._slotTokens.get(slotId) !== token)
                return GLib.SOURCE_REMOVE;
            this._runFreezeReclaim(slotId, cg, token);
            return GLib.SOURCE_REMOVE;
        });
        this._timers.set(slotId, id);
    }

    _runFreezeReclaim(slotId, cgDir, token) {
        try {
            const proc = Gio.Subprocess.new(
                [CTL_BIN, 'reclaim', cgDir, this._tokenFile(slotId), token],
                Gio.SubprocessFlags.NONE
            );
            proc.wait_check_async(null, (p, res) => {
                if (this._destroyed || this._slotTokens.get(slotId) !== token)
                    return;
                try {
                    p.wait_check_finish(res);
                    this._mediaProtected.delete(slotId);
                    this._slotStates.set(slotId, 'reclaimed');
                } catch (_) {
                    const code = p.get_if_exited?.() ? p.get_exit_status() : -1;
                    if (code === EXIT_MEDIA_ACTIVE) {
                        this._mediaProtected.add(slotId);
                        this._slotStates.set(slotId, 'mediaProtected');
                    } else {
                        // Aborted (11) or unsafe/transient error: revert to active so next leave can retry cleanly
                        if (this._slotStates.get(slotId) === 'pending')
                            this._slotStates.set(slotId, 'active');
                    }
                }
            });
        } catch (e) {
            console.error(`[JonathanDesktop] resource reclaim failed (${slotId}): ${e.message}`);
            if (this._slotStates.get(slotId) === 'pending')
                this._slotStates.set(slotId, 'active');
        }
    }

    /**
     * Check if a PULSE window is silent (no active audio/video) before closing it
     * on desktop switch. Invokes `onSilent()` ONLY on verified silence (exit 0);
     * fails safe (`onMediaActive`) on active media OR unexpected probe errors.
     */
    checkWindowMediaAndAct(slotId, win, onSilent, onMediaActive = null) {
        if (this._destroyed || !win) {
            onSilent?.();
            return;
        }
        const cg = getWindowCgroupDir(win);
        if (!cg) {
            onSilent?.();
            return;
        }
        try {
            const proc = Gio.Subprocess.new(
                [CTL_BIN, 'check-media', cg],
                Gio.SubprocessFlags.NONE
            );
            proc.wait_check_async(null, (p, res) => {
                if (this._destroyed) return;
                try {
                    p.wait_check_finish(res);
                    // Exit 0 = verified silent
                    this._mediaProtected.delete(slotId);
                    onSilent?.();
                } catch (_) {
                    const code = p.get_if_exited?.() ? p.get_exit_status() : -1;
                    if (code === EXIT_MEDIA_ACTIVE || onMediaActive) {
                        // Active media OR unexpected probe error -> fail-safe keep & re-check on sweep
                        this._mediaProtected.add(slotId);
                        onMediaActive?.();
                    }
                }
            });
        } catch (_) {
            if (onMediaActive) {
                this._mediaProtected.add(slotId);
                onMediaActive();
            }
        }
    }

    _sweepMediaProtected() {
        const freezeEnabled = Boolean(this._isFreezeEnabled?.());
        const slots = this._getSlots?.() ?? [];
        const presentIds = new Set(slots.map(s => s.id));

        // Prune IDs whose slots no longer exist so the 15s timer doesn't spin forever
        for (const id of [...this._mediaProtected]) {
            if (!presentIds.has(id))
                this._mediaProtected.delete(id);
        }

        const activeCgroups = new Set();
        for (const slot of slots) {
            if (slot.active) {
                const cg = getWindowCgroupDir(slot.win);
                if (cg) activeCgroups.add(cg);
            }
        }

        for (const slot of slots) {
            if (!this._mediaProtected.has(slot.id)) continue;
            if (slot.active || !slot.win) {
                this._mediaProtected.delete(slot.id);
                continue;
            }
            if (slot.onSilentClose) {
                // Always sweep lingering media-protected PULSE windows even if freeze-reclaim is OFF
                this.checkWindowMediaAndAct(slot.id, slot.win, () => {
                    if (!this._destroyed && !slot.active)
                        slot.onSilentClose();
                }, () => { /* still playing; keep in _mediaProtected */ });
            } else if (freezeEnabled) {
                const cg = getWindowCgroupDir(slot.win);
                if (cg && !activeCgroups.has(cg)) {
                    const token = `reclaim-${++this._gen}`;
                    this._writeToken(slot.id, token);
                    this._runFreezeReclaim(slot.id, cg, token);
                }
            } else {
                this._mediaProtected.delete(slot.id);
            }
        }
    }

    unfreezeAll() {
        for (const id of this._timers.values())
            GLib.source_remove(id);
        this._timers.clear();
        this._mediaProtected.clear();
        this._slotStates.clear();

        // Invalidate all in-flight token files so any running reclaim aborts immediately
        const abortTok = `abort-${++this._gen}`;
        for (const slotId of [...this._slotTokens.keys()])
            this._writeToken(slotId, abortTok);
        this._slotTokens.clear();
        this._trackedCgroups.clear();

        try {
            Gio.Subprocess.new([CTL_BIN, 'unfreeze-all'], Gio.SubprocessFlags.NONE);
        } catch (_) { /* ignore */ }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        if (this._sweepId) {
            GLib.source_remove(this._sweepId);
            this._sweepId = 0;
        }
        this.unfreezeAll();
    }
}
