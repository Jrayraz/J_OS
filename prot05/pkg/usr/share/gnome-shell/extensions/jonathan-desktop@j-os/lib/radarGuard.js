// J_OS-Sec Jonathan-DAR Persistence Prompt & Persistent Media Guard.
//
// Reads $XDG_RUNTIME_DIR/j-os-radar-state.json written by jonathan-dar-helper.py.
//  1. When leaving J_OS-Sec while Jonathan-DAR is actively scanning, prompts the user
//     ONCE per radar session: "Keep Persistent & Switch" vs "Kill Radar & Switch".
//  2. If the user approves persistence for that session, watches MPRIS2 media players
//     (music/video apps — never system notifications/UI sounds). If media playback
//     starts while Radar is still running persistently, immediately pauses media and
//     asks: "Kill Radar & Start Media" vs "Keep Radar (Don't Start Media)".

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Clutter from 'gi://Clutter';
import St from 'gi://St';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';

const MPRIS_PREFIX = 'org.mpris.MediaPlayer2.';
const MPRIS_PATH = '/org/mpris/MediaPlayer2';
const PLAYER_IFACE = 'org.mpris.MediaPlayer2.Player';
const PROPS_IFACE = 'org.freedesktop.DBus.Properties';

function stateFilePath() {
    return GLib.build_filenamev([GLib.get_user_runtime_dir(), 'j-os-radar-state.json']);
}

function pidAlive(pid) {
    const n = Number(pid);
    if (!Number.isInteger(n) || n <= 1) return false;
    return GLib.file_test(`/proc/${n}`, GLib.FileTest.IS_DIR);
}

function prettyPlayerName(busName) {
    const raw = String(busName || '').replace(MPRIS_PREFIX, '').split('.')[0] || 'Media Player';
    return raw.charAt(0).toUpperCase() + raw.slice(1);
}

export class RadarGuardController {
    constructor() {
        this._destroyed = false;
        this._persistentSessionId = null;
        this._activeDialog = null;
        this._mediaPromptPending = false;
        this._suppressedUntil = new Map(); // busName -> monotonic us
        this._ownerToBus = new Map();      // uniqueName -> wellKnown org.mpris.MediaPlayer2.*
        this._resumeTimers = new Set();

        this._propsSubId = 0;
        this._ownerSubId = 0;
        this._initMprisWatch();
    }

    readRadarState() {
        try {
            const path = stateFilePath();
            if (!GLib.file_test(path, GLib.FileTest.IS_REGULAR))
                return {active: false, pid: 0, sessionId: ''};
            const [ok, bytes] = GLib.file_get_contents(path);
            if (!ok || !bytes)
                return {active: false, pid: 0, sessionId: ''};
            const data = JSON.parse(new TextDecoder().decode(bytes));
            const pid = Number(data?.pid || 0);
            const active = Boolean(data?.scanning) && pidAlive(pid);
            const sessionId = active ? String(data?.session_id || '') : '';
            if (!active)
                this._persistentSessionId = null;
            return {active, pid, sessionId};
        } catch (_) {
            return {active: false, pid: 0, sessionId: ''};
        }
    }

    isRadarScanning() {
        return this.readRadarState().active;
    }

    isRadarPersistentActive() {
        const st = this.readRadarState();
        return Boolean(st.active && st.sessionId && this._persistentSessionId === st.sessionId);
    }

    stopRadarNow() {
        const st = this.readRadarState();
        this._persistentSessionId = null;
        if (st.active && st.pid > 1) {
            try {
                Gio.Subprocess.new(['/usr/bin/kill', '-USR1', String(st.pid)], Gio.SubprocessFlags.NONE);
            } catch (e) {
                console.error(`[JonathanDesktop] Failed to signal Jonathan-DAR stop: ${e.message}`);
            }
        }
    }

    /**
     * Gate switching away from J_OS-Sec when Jonathan-DAR is actively scanning.
     * Asks at most ONCE per active Jonathan-DAR session.
     */
    confirmDesktopSwitchAway(onProceed) {
        const st = this.readRadarState();
        if (!st.active) {
            onProceed?.();
            return;
        }
        if (st.sessionId && this._persistentSessionId === st.sessionId) {
            // Already approved persistence for this Jonathan-DAR run
            onProceed?.();
            return;
        }
        this._closeActiveDialog();
        const dialog = new ModalDialog.ModalDialog({styleClass: 'jos-modal'});
        this._activeDialog = dialog;
        dialog.connect('closed', () => {
            if (this._activeDialog === dialog) this._activeDialog = null;
        });

        const box = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'jos-modal-box',
        });
        box.add_child(new St.Label({
            text: 'Jonathan-DAR Scanner Is Active',
            style_class: 'jos-modal-title',
        }));
        const body = new St.Label({
            text: 'Jonathan-DAR is actively scanning on J_OS-Sec.\n\nKeep it running persistently across desktop switches (return to J_OS-Sec Workspace 1 to turn it off), or kill the scanner now?',
            style_class: 'jos-muted',
        });
        body.clutter_text.line_wrap = true;
        box.add_child(body);
        dialog.contentLayout.add_child(box);

        dialog.setButtons([
            {
                label: 'Cancel',
                key: Clutter.KEY_Escape,
                action: () => dialog.close(),
            },
            {
                label: 'Kill Radar & Switch',
                action: () => {
                    this.stopRadarNow();
                    dialog.close();
                    onProceed?.();
                },
            },
            {
                label: 'Keep Persistent & Switch',
                default: true,
                action: () => {
                    this._persistentSessionId = st.sessionId || `pid-${st.pid}`;
                    dialog.close();
                    onProceed?.();
                },
            },
        ]);
        dialog.open();
    }

    // ---- MPRIS2 Media Guard (fires ONLY when Radar is persistent & active) --

    _initMprisWatch() {
        try {
            const bus = Gio.DBus.session;
            this._refreshKnownPlayers();
            this._ownerSubId = bus.signal_subscribe(
                'org.freedesktop.DBus',
                'org.freedesktop.DBus',
                'NameOwnerChanged',
                '/org/freedesktop/DBus',
                null,
                Gio.DBusSignalFlags.NONE,
                (_conn, _sender, _path, _iface, _sig, params) => {
                    if (this._destroyed) return;
                    const [name, oldOwner, newOwner] = params.deep_unpack();
                    if (!String(name).startsWith(MPRIS_PREFIX)) return;
                    if (oldOwner) this._ownerToBus.delete(oldOwner);
                    if (newOwner) {
                        this._ownerToBus.set(newOwner, name);
                        // Check if the newly appeared player immediately started playing
                        if (this.isRadarPersistentActive())
                            this._probePlayerPlayback(name);
                    }
                }
            );
            this._propsSubId = bus.signal_subscribe(
                null,
                PROPS_IFACE,
                'PropertiesChanged',
                MPRIS_PATH,
                PLAYER_IFACE,
                Gio.DBusSignalFlags.NONE,
                (_conn, sender, _path, _iface, _sig, params) => {
                    if (this._destroyed) return;
                    if (!this.isRadarPersistentActive()) return;
                    const [_ifaceName, changed] = params.deep_unpack();
                    const statusVar = changed?.PlaybackStatus;
                    if (!statusVar) return;
                    const status = String(statusVar.deep_unpack?.() ?? statusVar);
                    if (status === 'Playing') {
                        const busName = this._ownerToBus.get(sender) || sender;
                        this._handleMediaStarted(busName);
                    }
                }
            );
        } catch (e) {
            console.error(`[JonathanDesktop] RadarGuard MPRIS watch failed: ${e.message}`);
        }
    }

    _refreshKnownPlayers() {
        try {
            Gio.DBus.session.call(
                'org.freedesktop.DBus',
                '/org/freedesktop/DBus',
                'org.freedesktop.DBus',
                'ListNames',
                null,
                null,
                Gio.DBusCallFlags.NONE,
                1500,
                null,
                (conn, res) => {
                    if (this._destroyed) return;
                    try {
                        const [names] = conn.call_finish(res).deep_unpack();
                        for (const name of names) {
                            if (!String(name).startsWith(MPRIS_PREFIX)) continue;
                            conn.call(
                                'org.freedesktop.DBus',
                                '/org/freedesktop/DBus',
                                'org.freedesktop.DBus',
                                'GetNameOwner',
                                new GLib.Variant('(s)', [name]),
                                null,
                                Gio.DBusCallFlags.NONE,
                                1000,
                                null,
                                (c2, r2) => {
                                    if (this._destroyed) return;
                                    try {
                                        const [owner] = c2.call_finish(r2).deep_unpack();
                                        if (owner) this._ownerToBus.set(owner, name);
                                    } catch (_) {}
                                }
                            );
                        }
                    } catch (_) {}
                }
            );
        } catch (_) {}
    }

    _probePlayerPlayback(busName) {
        try {
            Gio.DBus.session.call(
                busName,
                MPRIS_PATH,
                PROPS_IFACE,
                'Get',
                new GLib.Variant('(ss)', [PLAYER_IFACE, 'PlaybackStatus']),
                null,
                Gio.DBusCallFlags.NONE,
                1000,
                null,
                (conn, res) => {
                    if (this._destroyed || !this.isRadarPersistentActive()) return;
                    try {
                        const [val] = conn.call_finish(res).deep_unpack();
                        const status = String(val?.deep_unpack?.() ?? val);
                        if (status === 'Playing')
                            this._handleMediaStarted(busName);
                    } catch (_) {}
                }
            );
        } catch (_) {}
    }

    _callPlayerMethod(busName, method) {
        try {
            Gio.DBus.session.call(
                busName,
                MPRIS_PATH,
                PLAYER_IFACE,
                method,
                null,
                null,
                Gio.DBusCallFlags.NONE,
                1500,
                null,
                () => {}
            );
        } catch (_) {}
    }

    _handleMediaStarted(busName) {
        const nowUs = GLib.get_monotonic_time();
        const until = this._suppressedUntil.get(busName) ?? 0;
        if (nowUs < until || this._mediaPromptPending)
            return;

        // Hold playback immediately while asking the user
        this._suppressedUntil.set(busName, nowUs + 1_500_000);
        this._callPlayerMethod(busName, 'Pause');
        this._mediaPromptPending = true;

        this._closeActiveDialog();
        const dialog = new ModalDialog.ModalDialog({styleClass: 'jos-modal'});
        this._activeDialog = dialog;
        dialog.connect('closed', () => {
            if (this._activeDialog === dialog) this._activeDialog = null;
            this._mediaPromptPending = false;
        });

        const label = prettyPlayerName(busName);
        const box = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'jos-modal-box',
        });
        box.add_child(new St.Label({
            text: 'Media Playback vs. Jonathan-DAR Radar',
            style_class: 'jos-modal-title',
        }));
        const body = new St.Label({
            text: `${label} started playing media while Jonathan-DAR acoustic radar is running persistently.\n\nKill Jonathan-DAR and start media, or keep the radar running and cancel media playback?`,
            style_class: 'jos-muted',
        });
        body.clutter_text.line_wrap = true;
        box.add_child(body);
        dialog.contentLayout.add_child(box);

        dialog.setButtons([
            {
                label: 'Keep Radar (Cancel Media)',
                key: Clutter.KEY_Escape,
                action: () => {
                    this._suppressedUntil.set(busName, GLib.get_monotonic_time() + 1_500_000);
                    this._callPlayerMethod(busName, 'Pause');
                    dialog.close();
                },
            },
            {
                label: 'Kill Radar & Start Media',
                default: true,
                action: () => {
                    this.stopRadarNow();
                    dialog.close();
                    this._suppressedUntil.set(busName, GLib.get_monotonic_time() + 2_000_000);
                    const tid = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 250, () => {
                        this._resumeTimers.delete(tid);
                        if (!this._destroyed)
                            this._callPlayerMethod(busName, 'Play');
                        return GLib.SOURCE_REMOVE;
                    });
                    this._resumeTimers.add(tid);
                },
            },
        ]);
        dialog.open();
    }

    _closeActiveDialog() {
        if (this._activeDialog) {
            try { this._activeDialog.close(); } catch (_) {}
            this._activeDialog = null;
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._closeActiveDialog();
        for (const tid of this._resumeTimers)
            GLib.source_remove(tid);
        this._resumeTimers.clear();
        try {
            if (this._propsSubId) Gio.DBus.session.signal_unsubscribe(this._propsSubId);
            if (this._ownerSubId) Gio.DBus.session.signal_unsubscribe(this._ownerSubId);
        } catch (_) {}
        this._propsSubId = 0;
        this._ownerSubId = 0;
        this._ownerToBus.clear();
        this._suppressedUntil.clear();
    }
}
