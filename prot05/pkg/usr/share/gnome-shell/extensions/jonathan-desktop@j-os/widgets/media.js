import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import Soup from 'gi://Soup?version=3.0';
import {Slider} from 'resource:///org/gnome/shell/ui/slider.js';
import * as Volume from 'resource:///org/gnome/shell/ui/status/volume.js';
import {card, hbox, vbox, iconButton, button, clampText, Sources} from './common.js';

const PREFIX = 'org.mpris.MediaPlayer2.';
const MPRIS_PATH = '/org/mpris/MediaPlayer2';
const PLAYER_IFACE = 'org.mpris.MediaPlayer2.Player';
const DEFAULT_ART = 'audio-x-generic-symbolic';
const MAX_ART_BYTES = 2 * 1024 * 1024;

function playerLabel(busName) {
    const raw = busName.slice(PREFIX.length).split('.')[0] || 'player';
    return raw.charAt(0).toUpperCase() + raw.slice(1);
}

function fmtTime(usec) {
    const total = Math.max(0, Math.floor((Number(usec) || 0) / 1e6));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = n => String(n).padStart(2, '0');
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

const MAX_ART_CACHE_FILES = 24;

function artCacheDir() {
    const dir = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'j-os-art']);
    try { GLib.mkdir_with_parents(dir, 0o700); } catch (_) {}
    return dir;
}

function pruneArtCache(dir) {
    try {
        const gdir = Gio.File.new_for_path(dir);
        const en = gdir.enumerate_children('standard::name,time::modified', Gio.FileQueryInfoFlags.NONE, null);
        const items = [];
        let info;
        while ((info = en.next_file(null)) !== null) {
            const name = info.get_name();
            if (!name.endsWith('.img')) continue;
            items.push({name, mtime: info.get_attribute_uint64('time::modified')});
        }
        en.close(null);
        if (items.length <= MAX_ART_CACHE_FILES) return;
        items.sort((a, b) => a.mtime - b.mtime);
        const drop = items.slice(0, items.length - MAX_ART_CACHE_FILES);
        for (const it of drop) {
            try { GLib.unlink(GLib.build_filenamev([dir, it.name])); } catch (_) {}
        }
    } catch (_) { /* ignore */ }
}

function artCachePath(key) {
    const dir = artCacheDir();
    pruneArtCache(dir);
    const cs = GLib.Checksum.new(GLib.ChecksumType.SHA256);
    cs.update(new TextEncoder().encode(key));
    return GLib.build_filenamev([dir, `${cs.get_string().slice(0, 24)}.img`]);
}

/**
 * Now Playing widget:
 *  - Event-driven MPRIS2 discovery & metadata updates (handles owner swaps).
 *  - Async Soup3 album-art fetching & base64 data: decoding with DEFAULT_ART fallback.
 *  - Interactive track progress / seek slider supporting drag, click, scroll, and arrows.
 *  - System volume slider + mute button backed by GNOME's MixerControl.
 */
export class MediaWidget {
    constructor() {
        this._bus = Gio.DBus.session;
        this._cancellable = new Gio.Cancellable();
        this._artCancellable = null;
        this._soup = null;
        this._sources = new Sources();
        this._players = new Map();
        this._active = null;
        this._pinned = null;
        this._artUrl = null;
        this._theme = null;
        this._seeking = false;
        this._syncingSeek = false;
        this._seekDebounceId = 0;
        this._syncingVolume = false;
        this._tickCount = 0;
        this._destroyed = false;

        try {
            this._soup = new Soup.Session({timeout: 5});
        } catch (_) {
            this._soup = null;
        }

        const ui = card('NOW PLAYING://', 'jos-media-card');
        this.actor = ui.box;
        this._titleLabel = ui.titleLabel;
        this._switch = button('', () => this._cyclePlayer(), 'jos-chip');
        this._switch.visible = false;
        ui.header.add_child(this._switch);

        // Top row: album art + track metadata + transport controls
        const body = hbox({style_class: 'jos-media-body', x_expand: true, y_expand: true});
        this._artFrame = new St.Bin({style_class: 'jos-album-art-frame', y_align: Clutter.ActorAlign.CENTER});
        this._art = new St.Icon({icon_name: DEFAULT_ART, icon_size: 92, style_class: 'jos-album-art'});
        this._artFrame.set_child(this._art);
        body.add_child(this._artFrame);

        const info = vbox({style_class: 'jos-media-info', x_expand: true, y_align: Clutter.ActorAlign.CENTER});
        this._title = new St.Label({text: 'No active player', style_class: 'jos-media-title'});
        this._title.clutter_text.line_wrap = true;
        this._title.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        this._title.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        this._artist = new St.Label({text: '', style_class: 'jos-media-artist'});
        this._artist.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        this._status = new St.Label({text: 'Start music in any MPRIS player', style_class: 'jos-media-status'});
        this._status.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        info.add_child(this._title);
        info.add_child(this._artist);
        info.add_child(this._status);

        this._controls = hbox({style_class: 'jos-controls'});
        this._prev = iconButton('media-skip-backward-symbolic', () => this._call('Previous'), '', 15);
        this._play = iconButton('media-playback-start-symbolic', () => this._call('PlayPause'), 'jos-play', 15);
        this._next = iconButton('media-skip-forward-symbolic', () => this._call('Next'), '', 15);
        [this._prev, this._play, this._next].forEach(b => this._controls.add_child(b));
        info.add_child(this._controls);
        body.add_child(info);
        this.actor.add_child(body);

        // Interactive track progress / seek bar (drag, click, scroll wheel, and keyboard arrows)
        this._seekRow = hbox({style_class: 'jos-slider-row', x_expand: true});
        this._elapsedLabel = new St.Label({text: '0:00', style_class: 'jos-time-label', y_align: Clutter.ActorAlign.CENTER});
        this._seekSlider = new Slider(0);
        this._seekSlider.add_style_class_name('jos-slider');
        this._seekSlider.y_align = Clutter.ActorAlign.CENTER;
        this._durationLabel = new St.Label({text: '0:00', style_class: 'jos-time-label', y_align: Clutter.ActorAlign.CENTER});
        this._seekRow.add_child(this._elapsedLabel);
        this._seekRow.add_child(this._seekSlider);
        this._seekRow.add_child(this._durationLabel);
        this.actor.add_child(this._seekRow);

        this._seekSlider.connect('drag-begin', () => {
            this._seeking = true;
            this._seekDebounceId = this._sources.remove(this._seekDebounceId);
        });
        this._seekSlider.connect('notify::value', () => {
            if (this._syncingSeek) return;
            const len = this._currentLengthUsec();
            if (len > 0) this._elapsedLabel.text = fmtTime(this._seekSlider.value * len);
            // Scroll-wheel / Left-Right arrow steps do not emit drag-end; commit after brief debounce
            if (!this._seeking && len > 0) {
                this._seekDebounceId = this._sources.remove(this._seekDebounceId);
                this._seekDebounceId = this._sources.timeout(140, () => {
                    this._seekDebounceId = 0;
                    if (!this._destroyed && !this._seeking)
                        this._commitSeek();
                    return false;
                });
            }
        });
        this._seekSlider.connect('drag-end', () => {
            this._seeking = false;
            this._seekDebounceId = this._sources.remove(this._seekDebounceId);
            this._commitSeek();
        });

        // System volume slider + mute toggle
        this._volRow = hbox({style_class: 'jos-slider-row', x_expand: true});
        this._muteBtn = iconButton('audio-volume-high-symbolic', () => this._toggleMute(), 'jos-vol-btn', 14);
        this._volSlider = new Slider(0);
        this._volSlider.add_style_class_name('jos-slider');
        this._volSlider.y_align = Clutter.ActorAlign.CENTER;
        this._volLabel = new St.Label({text: '0%', style_class: 'jos-time-label', y_align: Clutter.ActorAlign.CENTER});
        this._volRow.add_child(this._muteBtn);
        this._volRow.add_child(this._volSlider);
        this._volRow.add_child(this._volLabel);
        this.actor.add_child(this._volRow);

        this._volSlider.connect('notify::value', () => {
            if (!this._syncingVolume) this._applyVolume(this._volSlider.value);
        });

        this._initMixer();

        this._nameSub = this._bus.signal_subscribe(
            'org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged',
            '/org/freedesktop/DBus', 'org.mpris.MediaPlayer2',
            Gio.DBusSignalFlags.MATCH_ARG0_NAMESPACE,
            (_c, _s, _p, _i, _sig, params) => {
                const [name, , newOwner] = params.deep_unpack();
                if (!name.startsWith(PREFIX)) return;
                if (newOwner) this._addPlayer(name); else this._removePlayer(name);
            });

        this._bus.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
            'ListNames', null, new GLib.VariantType('(as)'), Gio.DBusCallFlags.NONE, -1,
            this._cancellable, (conn, res) => {
                if (this._destroyed) return;
                try {
                    const [names] = conn.call_finish(res).deep_unpack();
                    names.filter(n => n.startsWith(PREFIX)).forEach(n => this._addPlayer(n));
                } catch (e) { this._logError(e); }
            });

        // Smooth 1s track-position ticker + periodic D-Bus resync every 5s
        this._sources.seconds(1, () => {
            this._tickPosition();
            return true;
        });

        this._render();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed) return;
        this._theme = theme;
        this.actor.set_style(`background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
        this._titleLabel.set_style(`color: ${theme.accentColor};`);
        this._title.set_style(`color: ${theme.textColor};`);
        this._artist.set_style(`color: ${theme.textMuted};`);
        this._status.set_style(`color: ${theme.accentMuted};`);
        this._elapsedLabel.set_style(`color: ${theme.textMuted};`);
        this._durationLabel.set_style(`color: ${theme.textMuted};`);
        this._volLabel.set_style(`color: ${theme.textMuted};`);
        this._artFrame.set_style(`border-color: ${theme.accentBorder};`);
        this._play.set_style(`border-color: ${theme.accentColor}; color: ${theme.textColor};`);
        this._switch.set_style(`color: ${theme.textColor}; border-color: ${theme.accentBorder};`);
        const sliderStyle = `-barlevel-active-background-color: ${theme.accentColor};`;
        this._seekSlider.set_style(sliderStyle);
        this._volSlider.set_style(sliderStyle);
    }

    setSize(width, height) {
        const size = Math.round(Math.max(54, Math.min(height - 124, width * 0.34, 180)));
        this._art.icon_size = size;
        this._artFrame.set_size(size + 8, size + 8);
    }

    // ---- Volume (GNOME MixerControl) ----------------------------------------

    _initMixer() {
        this._mixer = null;
        this._mixerIds = [];
        this._stream = null;
        this._streamIds = [];
        try {
            this._mixer = Volume.getMixerControl();
            this._mixerIds.push(this._mixer.connect('default-sink-changed', () => this._bindSink()));
            this._mixerIds.push(this._mixer.connect('state-changed', () => this._bindSink()));
            this._bindSink();
        } catch (e) {
            console.error(`[JonathanDesktop] mixer unavailable: ${e.message}`);
            this._volRow.visible = false;
        }
    }

    _unbindSink() {
        if (this._stream) {
            for (const id of this._streamIds) { try { this._stream.disconnect(id); } catch (_) {} }
        }
        this._streamIds = [];
        this._stream = null;
    }

    _bindSink() {
        if (this._destroyed || !this._mixer) return;
        this._unbindSink();
        this._stream = this._mixer.get_default_sink();
        if (!this._stream) return;
        this._streamIds.push(this._stream.connect('notify::volume', () => this._syncVolumeUI()));
        this._streamIds.push(this._stream.connect('notify::is-muted', () => this._syncVolumeUI()));
        this._syncVolumeUI();
    }

    _syncVolumeUI() {
        if (this._destroyed || !this._stream || !this._mixer) return;
        const max = this._mixer.get_vol_max_norm() || 65536;
        const muted = this._stream.is_muted;
        const frac = muted ? 0 : Math.max(0, Math.min(1, this._stream.volume / max));
        this._syncingVolume = true;
        this._volSlider.value = frac;
        this._syncingVolume = false;
        this._volLabel.text = `${Math.round(frac * 100)}%`;
        this._muteBtn.josIcon.icon_name = (muted || frac === 0)
            ? 'audio-volume-muted-symbolic'
            : frac < 0.34 ? 'audio-volume-low-symbolic'
                : frac < 0.67 ? 'audio-volume-medium-symbolic'
                    : 'audio-volume-high-symbolic';
    }

    _applyVolume(frac) {
        if (!this._stream || !this._mixer) return;
        const clamped = Math.max(0, Math.min(1, frac));
        const max = this._mixer.get_vol_max_norm() || 65536;
        this._stream.volume = Math.round(clamped * max);
        this._stream.change_is_muted(clamped === 0);
        this._stream.push_volume();
        this._volLabel.text = `${Math.round(clamped * 100)}%`;
    }

    _toggleMute() {
        if (!this._stream || !this._mixer) return;
        const willUnmute = this._stream.is_muted;
        if (willUnmute && this._stream.volume === 0) {
            const max = this._mixer.get_vol_max_norm() || 65536;
            this._stream.volume = Math.round(0.25 * max);
            this._stream.push_volume();
        }
        this._stream.change_is_muted(!willUnmute);
    }

    // ---- MPRIS2 -------------------------------------------------------------

    _logError(e) {
        if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
            console.debug(`[JonathanDesktop] media: ${e.message}`);
    }

    _addPlayer(name) {
        if (this._destroyed) return;
        // Handle bus owner swap (player restarted under same well-known bus name)
        if (this._players.has(name)) {
            this._fetch(name);
            return;
        }
        const propSubId = this._bus.signal_subscribe(name, 'org.freedesktop.DBus.Properties',
            'PropertiesChanged', MPRIS_PATH, PLAYER_IFACE, Gio.DBusSignalFlags.NONE,
            () => this._fetch(name));
        const seekSubId = this._bus.signal_subscribe(name, PLAYER_IFACE,
            'Seeked', MPRIS_PATH, null, Gio.DBusSignalFlags.NONE,
            (_c, _s, _p, _i, _sig, params) => {
                const p = this._players.get(name);
                if (!p) return;
                try {
                    const [pos] = params.deep_unpack();
                    p.posUsec = Number(pos) || 0;
                    p.posAt = GLib.get_monotonic_time();
                    if (name === this._active) this._renderProgress();
                } catch (_) {}
            });
        this._players.set(name, {
            propSubId, seekSubId,
            status: 'Stopped', meta: {}, canSeek: true, rate: 1.0,
            posUsec: 0, posAt: GLib.get_monotonic_time(), lastActive: 0,
        });
        this._fetch(name);
    }

    _removePlayer(name) {
        if (this._destroyed) return;
        const p = this._players.get(name);
        if (!p) return;
        this._bus.signal_unsubscribe(p.propSubId);
        this._bus.signal_unsubscribe(p.seekSubId);
        this._players.delete(name);
        if (this._pinned === name) this._pinned = null;
        this._choose();
    }

    _fetch(name) {
        this._bus.call(name, MPRIS_PATH, 'org.freedesktop.DBus.Properties', 'GetAll',
            new GLib.Variant('(s)', [PLAYER_IFACE]), new GLib.VariantType('(a{sv})'),
            Gio.DBusCallFlags.NONE, 2000, this._cancellable, (conn, res) => {
                if (this._destroyed) return;
                const p = this._players.get(name);
                if (!p) return;
                try {
                    const [props] = conn.call_finish(res).recursiveUnpack();
                    p.status = props.PlaybackStatus ?? 'Stopped';
                    p.meta = props.Metadata ?? {};
                    p.canSeek = props.CanSeek !== false;
                    p.rate = Number(props.Rate ?? 1.0) || 1.0;
                    if (props.Position !== undefined) {
                        p.posUsec = Number(props.Position) || 0;
                        p.posAt = GLib.get_monotonic_time();
                    }
                    if (p.status === 'Playing') p.lastActive = Date.now();
                    this._choose();
                    if (props.Position === undefined)
                        this._fetchPosition(name);
                } catch (e) { this._logError(e); }
            });
    }

    _fetchPosition(name) {
        if (!name || this._destroyed) return;
        this._bus.call(name, MPRIS_PATH, 'org.freedesktop.DBus.Properties', 'Get',
            new GLib.Variant('(ss)', [PLAYER_IFACE, 'Position']), new GLib.VariantType('(v)'),
            Gio.DBusCallFlags.NONE, 1500, this._cancellable, (conn, res) => {
                if (this._destroyed) return;
                const p = this._players.get(name);
                if (!p) return;
                try {
                    const [pos] = conn.call_finish(res).recursiveUnpack();
                    p.posUsec = Number(pos) || 0;
                    p.posAt = GLib.get_monotonic_time();
                    if (name === this._active) this._renderProgress();
                } catch (_) { /* player may not expose Position */ }
            });
    }

    _currentLengthUsec() {
        const p = this._active ? this._players.get(this._active) : null;
        return Number(p?.meta?.['mpris:length'] ?? 0) || 0;
    }

    _estimatedPosUsec(p) {
        if (!p) return 0;
        let pos = p.posUsec;
        if (p.status === 'Playing') {
            const elapsed = Math.max(0, GLib.get_monotonic_time() - p.posAt);
            pos += elapsed * (p.rate || 1.0);
        }
        const len = Number(p.meta?.['mpris:length'] ?? 0) || 0;
        return len > 0 ? Math.max(0, Math.min(len, pos)) : Math.max(0, pos);
    }

    _tickPosition() {
        // Use actor.mapped so background desktop MediaWidget stops polling when screen is locked
        if (this._destroyed || !this._active || !this.actor?.mapped) return;
        const p = this._players.get(this._active);
        if (!p) return;
        if (p.status === 'Playing') {
            this._tickCount++;
            this._renderProgress();
            if (this._tickCount % 5 === 0) this._fetchPosition(this._active);
        }
    }

    _commitSeek() {
        const p = this._active ? this._players.get(this._active) : null;
        const len = this._currentLengthUsec();
        if (!p || len <= 0) return;
        const target = Math.round(Math.max(0, Math.min(1, this._seekSlider.value)) * len);
        const cur = this._estimatedPosUsec(p);
        p.posUsec = target;
        p.posAt = GLib.get_monotonic_time();
        this._renderProgress();

        const trackId = p.meta?.['mpris:trackid'];
        if (typeof trackId === 'string' && trackId.startsWith('/')) {
            this._bus.call(this._active, MPRIS_PATH, PLAYER_IFACE, 'SetPosition',
                new GLib.Variant('(ox)', [trackId, target]), null,
                Gio.DBusCallFlags.NONE, 2000, this._cancellable, (conn, res) => {
                    try {
                        conn.call_finish(res);
                    } catch (e) {
                        if (!this._destroyed && !e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                            this._seekOffset(target - cur);
                    }
                });
        } else {
            this._seekOffset(target - cur);
        }
    }

    _seekOffset(deltaUsec) {
        if (!this._active) return;
        this._bus.call(this._active, MPRIS_PATH, PLAYER_IFACE, 'Seek',
            new GLib.Variant('(x)', [Math.round(deltaUsec)]), null,
            Gio.DBusCallFlags.NONE, 2000, this._cancellable, (conn, res) => {
                try { conn.call_finish(res); } catch (e) { this._logError(e); }
            });
    }

    _renderProgress() {
        if (this._destroyed || this._seeking) return;
        const p = this._active ? this._players.get(this._active) : null;
        const len = this._currentLengthUsec();
        this._syncingSeek = true;
        try {
            if (!p || len <= 0) {
                if (this._seekSlider.value !== 0) this._seekSlider.value = 0;
                if (this._seekSlider.reactive) this._seekSlider.reactive = false;
                if (this._elapsedLabel.text !== '0:00') this._elapsedLabel.text = '0:00';
                if (this._durationLabel.text !== '0:00') this._durationLabel.text = '0:00';
                return;
            }
            const pos = this._estimatedPosUsec(p);
            const canSeek = p.canSeek !== false;
            const frac = Math.max(0, Math.min(1, pos / len));
            const elapsed = fmtTime(pos);
            const dur = fmtTime(len);
            if (this._seekSlider.reactive !== canSeek) this._seekSlider.reactive = canSeek;
            if (Math.abs(this._seekSlider.value - frac) > 0.0005) this._seekSlider.value = frac;
            if (this._elapsedLabel.text !== elapsed) this._elapsedLabel.text = elapsed;
            if (this._durationLabel.text !== dur) this._durationLabel.text = dur;
        } finally {
            this._syncingSeek = false;
        }
    }

    _choose() {
        const names = [...this._players.keys()];
        let pick = null;
        if (this._pinned && this._players.has(this._pinned)) pick = this._pinned;
        else pick = names.find(n => this._players.get(n).status === 'Playing')
            ?? names.sort((a, b) => this._players.get(b).lastActive - this._players.get(a).lastActive)[0]
            ?? null;
        this._active = pick;
        this._render();
    }

    _cyclePlayer() {
        const names = [...this._players.keys()];
        if (names.length < 2) return;
        const i = names.indexOf(this._active);
        this._pinned = names[(i + 1) % names.length];
        this._choose();
    }

    _setDefaultArt() {
        this._art.gicon = null;
        this._art.icon_name = DEFAULT_ART;
    }

    _updateArt(artUrl) {
        if (artUrl === this._artUrl) return;
        this._artUrl = artUrl;
        if (this._artCancellable) {
            this._artCancellable.cancel();
            this._artCancellable = null;
        }
        if (!artUrl) {
            this._setDefaultArt();
            return;
        }

        // Local filesystem path or file:// URI
        if (artUrl.startsWith('/') || artUrl.startsWith('file://')) {
            try {
                const file = artUrl.startsWith('/')
                    ? Gio.File.new_for_path(artUrl)
                    : Gio.File.new_for_uri(artUrl);
                const localPath = file.get_path();
                if (localPath && GLib.file_test(localPath, GLib.FileTest.IS_REGULAR)) {
                    this._art.gicon = Gio.FileIcon.new(file);
                    return;
                }
            } catch (_) { /* fall through */ }
            this._setDefaultArt();
            return;
        }

        // data:image/...;base64,... URI (used by Chromium/YouTube/Suno MPRIS)
        const dataMatch = artUrl.match(/^data:image\/[a-z0-9.+-]+(?:;[^;,]*)*;base64,(.+)$/i);
        if (dataMatch) {
            try {
                const raw = GLib.base64_decode(dataMatch[1]);
                if (raw && raw.length > 0 && raw.length <= MAX_ART_BYTES) {
                    const cached = artCachePath(artUrl);
                    GLib.file_set_contents(cached, raw);
                    this._art.gicon = Gio.FileIcon.new(Gio.File.new_for_path(cached));
                    return;
                }
            } catch (_) { /* fall through */ }
            this._setDefaultArt();
            return;
        }

        // Remote http(s):// art — keep DEFAULT_ART until async Soup3 download succeeds
        if (/^https?:\/\//i.test(artUrl) && this._soup) {
            const cached = artCachePath(artUrl);
            if (GLib.file_test(cached, GLib.FileTest.IS_REGULAR)) {
                this._art.gicon = Gio.FileIcon.new(Gio.File.new_for_path(cached));
                return;
            }
            this._setDefaultArt();
            const cancel = new Gio.Cancellable();
            this._artCancellable = cancel;
            try {
                const msg = Soup.Message.new('GET', artUrl);
                if (!msg) return;
                this._soup.send_and_read_async(msg, GLib.PRIORITY_LOW, cancel, (sess, res) => {
                    if (this._destroyed || this._artUrl !== artUrl) return;
                    try {
                        const bytes = sess.send_and_read_finish(res);
                        const status = msg.get_status();
                        const data = bytes?.get_data();
                        if (status >= 200 && status < 300 && data && data.length > 0 && data.length <= MAX_ART_BYTES) {
                            GLib.file_set_contents(cached, data);
                            this._art.gicon = Gio.FileIcon.new(Gio.File.new_for_path(cached));
                        }
                    } catch (_) {
                        // Keep DEFAULT_ART cleanly on timeout / offline / cancel
                    }
                });
            } catch (_) {
                this._setDefaultArt();
            }
            return;
        }

        this._setDefaultArt();
    }

    _render() {
        if (this._destroyed) return;
        const p = this._active ? this._players.get(this._active) : null;
        this._switch.visible = this._players.size > 1;
        this._controls.visible = !!p;
        this._seekRow.visible = !!p;

        if (!p) {
            this._title.text = 'No active player';
            this._artist.text = '';
            this._status.text = 'Start music in any MPRIS player';
            this._updateArt('');
            this._renderProgress();
            return;
        }

        const m = p.meta;
        const artists = m['xesam:artist'];
        this._title.text = clampText(m['xesam:title'] || 'Unknown track', 70);
        this._artist.text = clampText(Array.isArray(artists) ? artists.join(', ') : artists ?? '', 44);
        this._status.text = `${playerLabel(this._active)} · ${p.status}`;
        this._switch.josLabel.text = `${playerLabel(this._active)} ⇄`;
        this._play.josIcon.icon_name = p.status === 'Playing'
            ? 'media-playback-pause-symbolic' : 'media-playback-start-symbolic';

        this._updateArt(String(m['mpris:artUrl'] ?? ''));
        this._renderProgress();
    }

    _call(method) {
        if (!this._active) return;
        this._bus.call(this._active, MPRIS_PATH, PLAYER_IFACE, method, null, null,
            Gio.DBusCallFlags.NONE, 2000, this._cancellable, (conn, res) => {
                try { conn.call_finish(res); } catch (e) { this._logError(e); }
            });
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        this._cancellable.cancel();
        if (this._artCancellable) {
            this._artCancellable.cancel();
            this._artCancellable = null;
        }
        try { this._soup?.abort(); } catch (_) {}
        this._soup = null;
        this._unbindSink();
        if (this._mixer) {
            for (const id of this._mixerIds) { try { this._mixer.disconnect(id); } catch (_) {} }
        }
        this._mixerIds = [];
        if (this._nameSub) this._bus.signal_unsubscribe(this._nameSub);
        for (const p of this._players.values()) {
            this._bus.signal_unsubscribe(p.propSubId);
            this._bus.signal_unsubscribe(p.seekSubId);
        }
        this._players.clear();
        this.actor.destroy();
    }
}
