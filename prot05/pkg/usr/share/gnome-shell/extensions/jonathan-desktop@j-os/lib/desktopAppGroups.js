// J_OS Desktop Application Groups — STRICTLY scoped to BASE Desktop, Workspace 4.
//
// Architecture:
//   - Mounts a transparent, non-reactive `St.Widget` layer inside `global.window_group`,
//     kept strictly ABOVE DING's bottom desktop-grid window (`win.customJS_ding._keepAtBottom`)
//     and strictly BELOW every normal application window.
//   - Empty desktop space passes all clicks, right-clicks, and drags straight through to
//     Ubuntu's native Desktop Icons NG (DING) untouched.
//   - Strictly active ONLY when:
//       activeDesktop === 'base'
//       AND active workspace index === targetWsIdx (0-based 3 = human Workspace 4)
//       AND !Main.sessionMode.isLocked
//       AND !Main.overview.visible
//   - Uses per-user storage `~/.local/share/j-os/ws4-app-groups.json` via `AppGroupsStore`.
//   - NEVER modifies `org.gnome.desktop.app-folders` or deletes/moves user `.desktop` files.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GioUnix from 'gi://GioUnix';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Pango from 'gi://Pango';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {
    AppGroupsStore,
    TILE_WIDTH,
    TILE_HEIGHT,
    clampGroupPosition,
    parseDroppedUriList,
    appRefFromLocalPath,
} from './appGroupsStore.js';

const DRAG_THRESHOLD_PX = 8;
const EXTERNAL_DROP_HIT_PAD_PX = 6;
const DesktopAppInfo = GioUnix?.DesktopAppInfo ?? Gio.DesktopAppInfo;

function resolveAppInfo(appRef) {
    if (!appRef) return null;
    try {
        if (appRef.desktopPath && GLib.file_test(appRef.desktopPath, GLib.FileTest.EXISTS)) {
            if (appRef.desktopPath.toLowerCase().endsWith('.desktop') &&
                GLib.file_test(appRef.desktopPath, GLib.FileTest.IS_REGULAR)) {
                const info = DesktopAppInfo.new_from_filename(appRef.desktopPath);
                if (info) {
                    return {
                        key: appRef.key,
                        name: info.get_display_name?.() || info.get_name?.() || appRef.desktopId,
                        gicon: info.get_icon?.() ?? new Gio.ThemedIcon({name: 'application-x-executable'}),
                        desktopInfo: info,
                        shellApp: null,
                        fileUri: null,
                        isDesktopShortcut: true,
                    };
                }
            } else {
                // Regular desktop file or folder dropped from ~/Desktop into a group
                const gfile = Gio.File.new_for_path(appRef.desktopPath);
                const finfo = gfile.query_info(
                    'standard::display-name,standard::icon',
                    Gio.FileQueryInfoFlags.NONE,
                    null
                );
                const isDir = GLib.file_test(appRef.desktopPath, GLib.FileTest.IS_DIR);
                return {
                    key: appRef.key,
                    name: finfo.get_display_name?.() || appRef.desktopId || GLib.path_get_basename(appRef.desktopPath),
                    gicon: finfo.get_icon?.() ?? new Gio.ThemedIcon({name: isDir ? 'folder' : 'text-x-generic'}),
                    desktopInfo: null,
                    shellApp: null,
                    fileUri: gfile.get_uri(),
                    isDesktopShortcut: true,
                };
            }
        }
    } catch (_) { /* fall through */ }

    const id = appRef.desktopId || appRef.key;
    if (id) {
        try {
            const shellApp = Shell.AppSystem.get_default().lookup_app(id);
            if (shellApp) {
                const info = shellApp.get_app_info?.() ?? null;
                return {
                    key: appRef.key,
                    name: shellApp.get_name() || id,
                    gicon: info?.get_icon?.() ?? new Gio.ThemedIcon({name: 'application-x-executable'}),
                    desktopInfo: info,
                    shellApp,
                    fileUri: null,
                    isDesktopShortcut: false,
                };
            }
        } catch (_) { /* fall through */ }
        try {
            const info = DesktopAppInfo.new(id);
            if (info) {
                return {
                    key: appRef.key,
                    name: info.get_display_name?.() || info.get_name?.() || id,
                    gicon: info.get_icon?.() ?? new Gio.ThemedIcon({name: 'application-x-executable'}),
                    desktopInfo: info,
                    shellApp: null,
                    fileUri: null,
                    isDesktopShortcut: false,
                };
            }
        } catch (_) { /* ignore */ }
    }

    return {
        key: appRef.key,
        name: (appRef.desktopId || appRef.key).replace(/\.desktop$/i, ''),
        gicon: new Gio.ThemedIcon({name: 'application-x-executable'}),
        desktopInfo: null,
        shellApp: null,
        fileUri: null,
        isDesktopShortcut: Boolean(appRef.desktopPath),
    };
}

function listDesktopDirShortcuts() {
    const out = [];
    const desktopDir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP);
    if (!desktopDir || !GLib.file_test(desktopDir, GLib.FileTest.IS_DIR))
        return out;
    try {
        const dir = Gio.File.new_for_path(desktopDir);
        const en = dir.enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let finfo;
        while ((finfo = en.next_file(null)) !== null) {
            const name = finfo.get_name();
            if (!name.endsWith('.desktop')) continue;
            const fullPath = GLib.build_filenamev([desktopDir, name]);
            try {
                const dinfo = DesktopAppInfo.new_from_filename(fullPath);
                if (!dinfo) continue;
                out.push({
                    key: fullPath,
                    desktopId: name,
                    desktopPath: fullPath,
                    name: dinfo.get_display_name?.() || dinfo.get_name?.() || name.replace(/\.desktop$/i, ''),
                    gicon: dinfo.get_icon?.() ?? new Gio.ThemedIcon({name: 'application-x-executable'}),
                    badge: 'Desktop',
                });
            } catch (_) { /* skip invalid desktop file */ }
        }
        en.close(null);
    } catch (_) { /* ignore */ }
    out.sort((a, b) => a.name.localeCompare(b.name));
    return out;
}

function listInstalledApplications() {
    const out = [];
    const seenIds = new Set();
    try {
        for (const info of Gio.AppInfo.get_all()) {
            if (!(info instanceof DesktopAppInfo)) continue;
            if (!info.should_show()) continue;
            const id = info.get_id();
            if (!id || seenIds.has(id)) continue;
            // Skip J_OS internal pinned webapp/pulse slot tiles
            const low = id.toLowerCase();
            if (low.startsWith('jos-pulse-ws')) continue;
            seenIds.add(id);
            out.push({
                key: id,
                desktopId: id,
                desktopPath: '',
                name: info.get_display_name?.() || info.get_name?.() || id,
                gicon: info.get_icon?.() ?? new Gio.ThemedIcon({name: 'application-x-executable'}),
                badge: 'App',
            });
        }
    } catch (_) { /* ignore */ }
    out.sort((a, b) => a.name.localeCompare(b.name));
    return out;
}

function launchAppOnWorkspace(resolved, workspaceIndex) {
    if (!resolved) return false;
    try {
        const ctx = global.create_app_launch_context(0, workspaceIndex);
        if (resolved.desktopInfo) {
            resolved.desktopInfo.launch([], ctx);
            return true;
        }
        if (resolved.shellApp) {
            resolved.shellApp.launch(0, workspaceIndex, Shell.AppLaunchGpu.APP_PREF);
            return true;
        }
        if (resolved.fileUri) {
            Gio.AppInfo.launch_default_for_uri(resolved.fileUri, ctx);
            return true;
        }
    } catch (e) {
        console.error(`[JonathanDesktop] Failed to launch "${resolved.name}": ${e.message}`);
        Main.notify('J_OS Desktop Groups', `Could not launch "${resolved.name}": ${e.message}`);
    }
    return false;
}

export class DesktopAppGroupsController {
    /**
     * @param {object} opts
     * @param {() => number} opts.getWorkspaceIndex   0-based target workspace index (default 3 = WS4)
     * @param {() => boolean} opts.isBaseActive       true ONLY when J_OS desktop mode is BASE
     * @param {() => object|null} opts.getWorkArea    returns usable work area {x,y,width,height}
     * @param {() => object|null} [opts.getTheme]     optional J_OS theme object
     * @param {() => void} [opts.onDisableFeature]    optional callback when user disables feature from menu
     */
    constructor({getWorkspaceIndex, isBaseActive, getWorkArea, getTheme = null, onDisableFeature = null}) {
        this._getWorkspaceIndex = getWorkspaceIndex;
        this._isBaseActive = isBaseActive;
        this._getWorkArea = getWorkArea;
        this._getTheme = getTheme;
        this._onDisableFeature = onDisableFeature;

        this._store = new AppGroupsStore();
        this._destroyed = false;
        this._tileWidgets = new Map(); // groupId -> {actor, group}
        this._activeMenu = null;
        this._activeMenuManager = null;
        this._openFolder = null; // {groupId, backdrop, panel, keyId, itemActors}
        this._dragState = null;  // active pointer-captured group drag OR shortcut drag
        this._dragGrab = null;   // Clutter.Grab returned by global.stage.grab(...)
        this._dragGrabRevokedId = 0;
        this._suppressClickUntilUs = 0;
        this._restackIdleId = 0;
        this._dingRefreshId = 0;
        this._dingQuickRefreshId = 0;
        this._extDnd = null;     // active external Wayland/X11 drag from DING/Files

        // Dedicated grab event actor (identical to GNOME Shell's ui/dnd.js pattern):
        // Clutter delivers events to the grabbed actor's 'event' signal rather than
        // global.stage's 'captured-event' while a stage grab is active.
        this._dragEventActor = new Clutter.Actor({width: 0, height: 0, reactive: true});
        Main.uiGroup.add_child(this._dragEventActor);
        this._dragEventId = this._dragEventActor.connect('event', (_a, ev) => this._onGrabbedEvent(ev));

        // Non-reactive desktop container mounted inside global.window_group,
        // kept directly above DING's desktop-grid actor and strictly below all normal windows.
        this._layer = new St.Widget({
            name: 'JosBaseWs4AppGroupsLayer',
            reactive: false,
            visible: false,
            clip_to_allocation: false,
        });
        global.window_group.add_child(this._layer);

        // Compact unobtrusive "+ New Group" chip positioned at top-right of BASE WS4 work area
        this._createChip = new St.Button({
            style_class: 'jos-appgrp-new-btn',
            reactive: true,
            can_focus: true,
            track_hover: true,
            label: '+ New Group',
        });
        this._createChip.connect('button-press-event', (_a, ev) => {
            if (ev.get_button() === 3) {
                this._openLauncherChipMenu();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });
        this._createChip.connect('clicked', () => this._openCreateGroupDialog());
        this._layer.add_child(this._createChip);

        // Keep stacking strictly above DING and strictly below normal windows
        this._restackedId = global.display.connect('restacked', () => this._scheduleRestack());
        this._winCreatedId = global.display.connect('window-created', () => this._scheduleRestack());
        this._overviewShowId = Main.overview.connect('showing', () => this.sync());
        this._overviewHideId = Main.overview.connect('hidden', () => this.sync());

        // External Desktop (DING) -> Group drag-and-drop via Mutter Selection + Dnd
        this._selection = global.display.get_selection?.() ?? null;
        this._selOwnerChangedId = this._selection
            ? this._selection.connect('owner-changed', (_sel, selType, source) => {
                if (selType !== Meta.SelectionType.SELECTION_DND)
                    return;
                if (source)
                    this._onExternalDndBegin();
                else
                    this._onExternalDndEnd();
            })
            : 0;
        this._metaDnd = global.backend.get_dnd?.() ?? null;
        this._dndEnterId = this._metaDnd
            ? this._metaDnd.connect('dnd-enter', () => this._onExternalDndBegin())
            : 0;
        this._dndPosId = this._metaDnd
            ? this._metaDnd.connect('dnd-position-change', (_dnd, x, y) => this._onExternalDndMotion(x, y))
            : 0;
        this._dndLeaveId = this._metaDnd
            ? this._metaDnd.connect('dnd-leave', () => this._onExternalDndEnd())
            : 0;

        this._syncHiddenAndRefreshDing(true);
        this._rebuildTiles();
        this.sync();
    }

    /**
     * DING's directory monitor ignores dotfile events (`.hidden` starts with `.`),
     * and GLib's localfile `.hidden` cache has a 5s TTL. Syncing `.hidden` followed
     * by an immediate + 5.2s debounced non-dot poke causes DING to re-enumerate
     * `~/Desktop` cleanly with zero flicker and without touching any user file.
     */
    _pokeDingDirectoryMonitor() {
        try {
            const deskDir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP);
            if (!deskDir || !GLib.file_test(deskDir, GLib.FileTest.IS_DIR))
                return;
            const probe = GLib.build_filenamev([deskDir, `jos-ding-sync-${Date.now()}.tmp`]);
            GLib.file_set_contents(probe, '');
            GLib.unlink(probe);
        } catch (_) { /* ignore */ }
    }

    _syncHiddenAndRefreshDing(hideGrouped = true) {
        const changed = this._store.syncHiddenDesktopIcons(hideGrouped);
        if (!changed)
            return;
        this._pokeDingDirectoryMonitor();
        if (this._dingQuickRefreshId) {
            try { GLib.source_remove(this._dingQuickRefreshId); } catch (_) {}
            this._dingQuickRefreshId = 0;
        }
        if (this._dingRefreshId) {
            try { GLib.source_remove(this._dingRefreshId); } catch (_) {}
            this._dingRefreshId = 0;
        }
        if (!this._destroyed) {
            this._dingQuickRefreshId = GLib.timeout_add(GLib.PRIORITY_LOW, 250, () => {
                this._dingQuickRefreshId = 0;
                if (!this._destroyed)
                    this._pokeDingDirectoryMonitor();
                return GLib.SOURCE_REMOVE;
            });
            this._dingRefreshId = GLib.timeout_add(GLib.PRIORITY_LOW, 5200, () => {
                this._dingRefreshId = 0;
                if (!this._destroyed)
                    this._pokeDingDirectoryMonitor();
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    _targetWsIndex() {
        const raw = Number(this._getWorkspaceIndex?.() ?? 3);
        return Number.isInteger(raw) && raw >= 2 && raw <= 3 ? raw : 3;
    }

    _workArea() {
        const wa = this._getWorkArea?.();
        if (wa && wa.width >= 200 && wa.height >= 200)
            return wa;
        try {
            const idx = Main.layoutManager.primaryIndex;
            return Main.layoutManager.getWorkAreaForMonitor(idx);
        } catch (_) {
            return {x: 0, y: 32, width: 1280, height: 720};
        }
    }

    _shouldShow() {
        if (this._destroyed) return false;
        if (Main.sessionMode.isLocked) return false;
        if (Main.overview?.visible) return false;
        if (!this._isBaseActive()) return false;
        return global.workspace_manager.get_active_workspace_index() === this._targetWsIndex();
    }

    /** Keep our layer strictly above DING desktop-grid actor(s) and strictly below every normal window. */
    _restackLayer() {
        if (this._destroyed || !this._layer) return;
        const parent = this._layer.get_parent();
        if (!parent) return;
        try {
            const children = parent.get_children();
            let topDingActor = null;
            for (const child of children) {
                if (child === this._layer) continue;
                const win = child.meta_window ?? null;
                if (win?.customJS_ding?._keepAtBottom)
                    topDingActor = child;
            }
            if (topDingActor) {
                parent.set_child_above_sibling(this._layer, topDingActor);
            } else {
                parent.set_child_at_index(this._layer, 0);
            }
        } catch (_) { /* ignore */ }
    }

    _scheduleRestack() {
        if (this._destroyed || this._restackIdleId) return;
        this._restackIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._restackIdleId = 0;
            if (!this._destroyed && this._layer?.visible)
                this._restackLayer();
            return GLib.SOURCE_REMOVE;
        });
    }

    applyTheme() {
        if (this._destroyed) return;
        const th = this._getTheme?.();
        if (!th) return;
        this._createChip?.set_style(
            `border-color: ${th.accentBorder}; color: ${th.textColor};`
        );
    }

    relayout() {
        if (this._destroyed || !this._layer) return;
        const wa = this._workArea();
        const m = Main.layoutManager.primaryMonitor;
        if (m) {
            this._layer.set_position(m.x, m.y);
            this._layer.set_size(m.width, m.height);
        }
        const ox = m ? m.x : 0;
        const oy = m ? m.y : 0;
        // Place "+ New Group" pill neatly at top-right of BASE WS4 work area
        const chipW = 104;
        this._createChip.set_position(
            Math.round(wa.x - ox + wa.width - chipW - 18),
            Math.round(wa.y - oy + 14)
        );
        for (const [gid, rec] of this._tileWidgets) {
            const pos = clampGroupPosition(rec.group.x, rec.group.y, wa);
            rec.actor.set_position(pos.x - ox, pos.y - oy);
        }
    }

    sync() {
        if (this._destroyed || !this._layer) return;
        const show = this._shouldShow();
        if (!show) {
            this._cancelDrag();
            this._cancelExternalDnd();
            this._closeContextMenu();
            this._closeFolderOverlay();
            if (this._layer.visible)
                this._layer.hide();
            return;
        }
        this.relayout();
        if (!this._layer.visible)
            this._layer.show();
        this._restackLayer();
        this.applyTheme();
    }

    // ---- Desktop group tiles ------------------------------------------------

    _rebuildTiles() {
        for (const rec of this._tileWidgets.values()) {
            try { rec.actor.destroy(); } catch (_) {}
        }
        this._tileWidgets.clear();

        const wa = this._workArea();
        const groups = this._store.getGroups();
        const m = Main.layoutManager.primaryMonitor;
        const ox = m ? m.x : 0;
        const oy = m ? m.y : 0;

        for (const g of groups) {
            const pos = clampGroupPosition(g.x, g.y, wa);
            g.x = pos.x;
            g.y = pos.y;
            const tile = this._createGroupTile(g);
            tile.set_position(pos.x - ox, pos.y - oy);
            this._layer.add_child(tile);
            this._tileWidgets.set(g.id, {actor: tile, group: g});
        }
        this.applyTheme();
    }

    _createGroupTile(group) {
        const tile = new St.BoxLayout({
            vertical: true,
            style_class: 'jos-appgrp-tile',
            reactive: true,
            can_focus: true,
            track_hover: true,
            width: TILE_WIDTH,
        });

        // Folder icon square with native 2x2 mini app-icon preview grid
        const folderBox = new St.Widget({
            style_class: 'jos-appgrp-folder-icon',
            layout_manager: new Clutter.GridLayout({
                row_spacing: 4,
                column_spacing: 4,
                row_homogeneous: true,
                column_homogeneous: true,
            }),
            width: 68,
            height: 68,
            x_align: Clutter.ActorAlign.CENTER,
        });

        const grid = folderBox.layout_manager;
        const previewApps = group.apps.slice(0, 4);
        if (previewApps.length === 0) {
            const emptyIcon = new St.Icon({
                icon_name: 'folder-symbolic',
                icon_size: 32,
                style_class: 'jos-appgrp-empty-icon',
                x_expand: true,
                y_expand: true,
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.CENTER,
            });
            grid.attach(emptyIcon, 0, 0, 2, 2);
        } else {
            previewApps.forEach((appRef, i) => {
                const info = resolveAppInfo(appRef);
                const icon = new St.Icon({
                    gicon: info.gicon,
                    icon_size: 24,
                    x_align: Clutter.ActorAlign.CENTER,
                    y_align: Clutter.ActorAlign.CENTER,
                });
                grid.attach(icon, i % 2, Math.floor(i / 2), 1, 1);
            });
        }

        const label = new St.Label({
            text: group.name,
            style_class: 'jos-appgrp-tile-label',
            x_align: Clutter.ActorAlign.CENTER,
        });
        label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        label.clutter_text.line_wrap = false;

        tile.add_child(folderBox);
        tile.add_child(label);

        tile.connect('button-press-event', (_actor, event) => {
            const btn = event.get_button();
            if (btn === 3) {
                this._cancelDrag();
                this._openGroupContextMenu(group.id, tile);
                return Clutter.EVENT_STOP;
            }
            if (btn === 1) {
                if (this._dragState)
                    this._cancelDrag();
                if (GLib.get_monotonic_time() < this._suppressClickUntilUs)
                    return Clutter.EVENT_STOP;
                const [sx, sy] = event.get_coords();
                this._beginGroupDragOrClick(group.id, tile, sx, sy);
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        return tile;
    }

    // ---- Pointer-captured dragging & single-click open/close ----------------

    _beginGroupDragOrClick(groupId, tile, startX, startY) {
        this._cancelDrag();
        const [origX, origY] = tile.get_position();
        this._dragState = {
            kind: 'group',
            groupId,
            tile,
            startX,
            startY,
            origX,
            origY,
            pressTimeUs: GLib.get_monotonic_time(),
            moved: false,
        };
        this._acquirePointerCapture();
    }

    _acquirePointerCapture() {
        this._releasePointerCapture();
        if (!this._dragEventActor)
            return;
        try {
            // True Clutter/Wayland pointer capture on our dedicated grab actor:
            // GNOME Shell 50 delivers all grabbed pointer & key events directly to
            // this._dragEventActor's 'event' signal (never dropped by fast movement
            // or DING underneath, and never bypassed like stage captured-event).
            this._dragGrab = global.stage.grab(this._dragEventActor);
            if (this._dragGrab) {
                this._dragGrabRevokedId = this._dragGrab.connect('notify::revoked', () => {
                    if (this._dragGrab?.is_revoked?.() && this._dragState)
                        this._cancelDrag();
                });
            }
        } catch (e) {
            console.error(`[JonathanDesktop] Pointer capture failed: ${e.message}`);
            this._dragGrab = null;
        }
    }

    _onGrabbedEvent(ev) {
        const d = this._dragState;
        if (!d) {
            this._releasePointerCapture();
            return Clutter.EVENT_PROPAGATE;
        }
        const type = ev.type();

        if (type === Clutter.EventType.MOTION || type === Clutter.EventType.TOUCH_UPDATE) {
            const [cx, cy] = ev.get_coords();
            if (type === Clutter.EventType.MOTION) {
                const mods = ev.get_state();
                if ((mods & Clutter.ModifierType.BUTTON1_MASK) === 0) {
                    // Ignore any stale pre-press queued motion within 35ms of press
                    if (GLib.get_monotonic_time() - (d.pressTimeUs ?? 0) < 35000)
                        return Clutter.EVENT_STOP;
                    // Primary button is no longer held: finish drag cleanly without opening
                    this._finishDrag(cx, cy, true);
                    return Clutter.EVENT_STOP;
                }
            }
            this._handleDragMotion(cx, cy);
            return Clutter.EVENT_STOP;
        }

        if (type === Clutter.EventType.BUTTON_RELEASE || type === Clutter.EventType.TOUCH_END) {
            if (type === Clutter.EventType.BUTTON_RELEASE && ev.get_button() !== 1)
                return Clutter.EVENT_STOP;
            const [cx, cy] = ev.get_coords();
            this._finishDrag(cx, cy, false);
            return Clutter.EVENT_STOP;
        }

        if (type === Clutter.EventType.TOUCH_CANCEL) {
            this._cancelDrag();
            return Clutter.EVENT_STOP;
        }

        if (type === Clutter.EventType.KEY_PRESS && ev.get_key_symbol() === Clutter.KEY_Escape) {
            this._cancelDrag();
            return Clutter.EVENT_STOP;
        }

        if (type === Clutter.EventType.BUTTON_PRESS)
            return Clutter.EVENT_STOP;

        return Clutter.EVENT_PROPAGATE;
    }

    _releasePointerCapture() {
        if (this._dragGrab) {
            if (this._dragGrabRevokedId) {
                try { this._dragGrab.disconnect(this._dragGrabRevokedId); } catch (_) {}
                this._dragGrabRevokedId = 0;
            }
            try { this._dragGrab.dismiss(); } catch (_) {}
            this._dragGrab = null;
        }
    }

    _clearDropHighlights() {
        for (const rec of this._tileWidgets.values())
            rec.actor.remove_style_class_name('jos-appgrp-drop-target');
        this._openFolder?.panel?.remove_style_class_name('jos-appgrp-drop-target');
    }

    _findGroupTileAtStageCoords(sx, sy, excludeGroupId = null, padPx = 0) {
        for (const [gid, rec] of this._tileWidgets) {
            if (gid === excludeGroupId) continue;
            const [tx, ty] = rec.actor.get_transformed_position();
            const [tw, th] = rec.actor.get_transformed_size();
            if (sx >= tx - padPx && sx <= tx + tw + padPx &&
                sy >= ty - padPx && sy <= ty + th + padPx)
                return gid;
        }
        return null;
    }

    // ---- External Desktop (DING / Files) -> Group Drag-and-Drop -------------

    _onExternalDndBegin() {
        if (this._destroyed || !this._shouldShow() || this._dragState)
            return;
        if (this._extDnd?.active)
            return;
        if (!this._selection)
            return;

        let mimetypes = [];
        try {
            mimetypes = this._selection.get_mimetypes(Meta.SelectionType.SELECTION_DND) ?? [];
        } catch (_) {
            mimetypes = [];
        }

        const preferredMime = ['text/uri-list', 'x-special/gnome-icon-list', 'x-special/ding-icon-list']
            .find(m => mimetypes.includes(m));
        if (!preferredMime)
            return;

        const cancellable = new Gio.Cancellable();
        const state = {
            active: true,
            mime: preferredMime,
            paths: [],
            transferDone: false,
            pendingDropGroupId: null,
            hoveredGroupId: null,
            lastX: -1,
            lastY: -1,
            cancelledByEsc: false,
            cancellable,
            pollId: 0,
            keyId: 0,
        };
        this._extDnd = state;

        // Read the dragged file URI list asynchronously while the Wayland data source is live
        try {
            const memStream = Gio.MemoryOutputStream.new_resizable();
            this._selection.transfer_async(
                Meta.SelectionType.SELECTION_DND,
                preferredMime,
                -1,
                memStream,
                cancellable,
                (sel, res) => {
                    try {
                        sel.transfer_finish(res);
                        memStream.close(null);
                        const bytes = memStream.steal_as_bytes();
                        const text = new TextDecoder().decode(bytes.get_data());
                        state.paths = parseDroppedUriList(text);
                    } catch (_) {
                        state.paths = [];
                    } finally {
                        state.transferDone = true;
                        if (state.pendingDropGroupId && !this._destroyed && this._shouldShow()) {
                            const targetGid = state.pendingDropGroupId;
                            state.pendingDropGroupId = null;
                            this._commitExternalDrop(targetGid, state.paths);
                        }
                    }
                }
            );
        } catch (_) {
            state.transferDone = true;
        }

        // Watch Escape key so cancelling a drag with Esc never adds items
        state.keyId = global.stage.connect('key-press-event', (_s, ev) => {
            if (ev.get_key_symbol() === Clutter.KEY_Escape)
                state.cancelledByEsc = true;
            return Clutter.EVENT_PROPAGATE;
        });

        // Lightweight pointer watcher (active ONLY during an in-flight desktop file drag on WS4)
        // ensures drop target highlight works even when DING receives Wayland motion directly.
        state.pollId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 40, () => {
            if (this._destroyed || this._extDnd !== state || !state.active || !this._shouldShow()) {
                state.pollId = 0;
                return GLib.SOURCE_REMOVE;
            }
            const [px, py] = global.get_pointer();
            this._onExternalDndMotion(px, py);
            return GLib.SOURCE_CONTINUE;
        });

        const [px, py] = global.get_pointer();
        this._onExternalDndMotion(px, py);
    }

    _resolveExternalDropTarget(x, y) {
        if (this._openFolder?.panel && this._isPointInsideOpenFolder(x, y))
            return {groupId: this._openFolder.groupId, isPopup: true};
        const gid = this._findGroupTileAtStageCoords(x, y, null, EXTERNAL_DROP_HIT_PAD_PX);
        return gid ? {groupId: gid, isPopup: false} : null;
    }

    _onExternalDndMotion(x, y) {
        const state = this._extDnd;
        if (!state?.active || !this._shouldShow())
            return;
        state.lastX = x;
        state.lastY = y;
        const target = this._resolveExternalDropTarget(x, y);
        const nextId = target?.groupId ?? null;
        if (nextId !== state.hoveredGroupId) {
            this._clearDropHighlights();
            state.hoveredGroupId = nextId;
            if (target?.isPopup) {
                this._openFolder?.panel?.add_style_class_name('jos-appgrp-drop-target');
            } else if (nextId) {
                this._tileWidgets.get(nextId)?.actor.add_style_class_name('jos-appgrp-drop-target');
            }
        }
    }

    _onExternalDndEnd() {
        const state = this._extDnd;
        if (!state?.active)
            return;
        state.active = false;
        this._extDnd = null;
        if (state.pollId) {
            try { GLib.source_remove(state.pollId); } catch (_) {}
            state.pollId = 0;
        }
        if (state.keyId) {
            try { global.stage.disconnect(state.keyId); } catch (_) {}
            state.keyId = 0;
        }
        this._clearDropHighlights();

        if (this._destroyed || !this._shouldShow()) {
            try { state.cancellable.cancel(); } catch (_) {}
            return;
        }

        const [px, py, mods] = global.get_pointer();
        const btn1StillHeld = (mods & Clutter.ModifierType.BUTTON1_MASK) !== 0;
        if (state.cancelledByEsc || btn1StillHeld) {
            try { state.cancellable.cancel(); } catch (_) {}
            return;
        }

        const hit = this._resolveExternalDropTarget(px, py);
        let targetGid = hit?.groupId ?? null;
        if (!targetGid && state.hoveredGroupId &&
            state.lastX >= 0 && Math.hypot(px - state.lastX, py - state.lastY) <= 24) {
            targetGid = state.hoveredGroupId;
        }
        if (!targetGid) {
            try { state.cancellable.cancel(); } catch (_) {}
            return;
        }

        if (state.transferDone) {
            this._commitExternalDrop(targetGid, state.paths);
        } else {
            // Transfer still finishing over local pipe; complete as soon as callback fires
            state.pendingDropGroupId = targetGid;
        }
    }

    _cancelExternalDnd() {
        const state = this._extDnd;
        if (!state)
            return;
        state.active = false;
        state.pendingDropGroupId = null;
        this._extDnd = null;
        try { state.cancellable.cancel(); } catch (_) {}
        if (state.pollId) {
            try { GLib.source_remove(state.pollId); } catch (_) {}
            state.pollId = 0;
        }
        if (state.keyId) {
            try { global.stage.disconnect(state.keyId); } catch (_) {}
            state.keyId = 0;
        }
        this._clearDropHighlights();
    }

    _commitExternalDrop(groupId, paths) {
        if (!groupId || !Array.isArray(paths) || paths.length === 0)
            return;
        const group = this._store.getGroup(groupId);
        if (!group)
            return;

        let addedCount = 0;
        let lastAddedName = '';
        for (const p of paths) {
            const ref = appRefFromLocalPath(p);
            if (!ref) continue;
            if (this._store.addApp(groupId, ref)) {
                addedCount++;
                lastAddedName = resolveAppInfo(ref)?.name || ref.desktopId;
            }
        }
        if (addedCount === 0)
            return;

        this._syncHiddenAndRefreshDing(true);
        this._rebuildTiles();
        if (this._openFolder?.groupId === groupId)
            this._openFolderOverlay(groupId);

        const msg = addedCount === 1
            ? `Added "${lastAddedName}" to "${group.name}"`
            : `Added ${addedCount} items to "${group.name}"`;
        Main.notify('J_OS Desktop Groups', msg);
    }

    _handleDragMotion(cx, cy) {
        const d = this._dragState;
        if (!d) return;
        const dx = cx - d.startX;
        const dy = cy - d.startY;
        if (!d.moved && Math.hypot(dx, dy) < DRAG_THRESHOLD_PX)
            return;

        if (d.kind === 'group') {
            if (!d.moved) {
                d.moved = true;
                d.tile.add_style_class_name('jos-appgrp-dragging');
            }
            const m = Main.layoutManager.primaryMonitor;
            const ox = m ? m.x : 0;
            const oy = m ? m.y : 0;
            const clamped = clampGroupPosition(d.origX + ox + dx, d.origY + oy + dy, this._workArea());
            d.tile.set_position(clamped.x - ox, clamped.y - oy);
            return;
        }

        if (d.kind === 'shortcut') {
            if (!d.moved) {
                d.moved = true;
                // Create floating drag ghost on uiGroup
                const ghost = new St.BoxLayout({
                    vertical: true,
                    style_class: 'jos-appgrp-drag-ghost',
                    reactive: false,
                });
                ghost.add_child(new St.Icon({
                    gicon: d.resolved.gicon,
                    icon_size: 40,
                    x_align: Clutter.ActorAlign.CENTER,
                }));
                ghost.add_child(new St.Label({
                    text: d.resolved.name,
                    style_class: 'jos-appgrp-item-label',
                    x_align: Clutter.ActorAlign.CENTER,
                }));
                Main.uiGroup.add_child(ghost);
                d.ghost = ghost;
                if (this._openFolder?.backdrop)
                    this._openFolder.backdrop.opacity = 90;
            }
            d.ghost?.set_position(Math.round(cx - 34), Math.round(cy - 34));
            this._clearDropHighlights();
            const overPanel = this._isPointInsideOpenFolder(cx, cy);
            if (!overPanel) {
                const targetGid = this._findGroupTileAtStageCoords(cx, cy, d.groupId);
                if (targetGid)
                    this._tileWidgets.get(targetGid)?.actor.add_style_class_name('jos-appgrp-drop-target');
            }
        }
    }

    _isPointInsideOpenFolder(sx, sy) {
        const panel = this._openFolder?.panel;
        if (!panel) return false;
        const [px, py] = panel.get_transformed_position();
        const [pw, ph] = panel.get_transformed_size();
        return sx >= px && sx <= px + pw && sy >= py && sy <= py + ph;
    }

    _finishDrag(cx, cy, forceNoClick = false) {
        const d = this._dragState;
        this._dragState = null;
        this._releasePointerCapture();
        this._clearDropHighlights();
        if (!d) return;

        if (d.kind === 'group') {
            d.tile.remove_style_class_name('jos-appgrp-dragging');
            if (!d.moved) {
                if (forceNoClick)
                    return;
                // Clean single click: toggle open/close
                if (this._openFolder?.groupId === d.groupId)
                    this._closeFolderOverlay();
                else
                    this._openFolderOverlay(d.groupId);
                return;
            }
            // Drag finished: persist position and suppress any trailing click so group NEVER opens
            this._suppressClickUntilUs = GLib.get_monotonic_time() + 250000;
            const m = Main.layoutManager.primaryMonitor;
            const ox = m ? m.x : 0;
            const oy = m ? m.y : 0;
            const [nx, ny] = d.tile.get_position();
            this._store.setGroupPosition(d.groupId, nx + ox, ny + oy, this._workArea());
            const rec = this._tileWidgets.get(d.groupId);
            if (rec) {
                rec.group.x = Math.round(nx + ox);
                rec.group.y = Math.round(ny + oy);
            }
            return;
        }

        if (d.kind === 'shortcut') {
            if (d.ghost) {
                try { d.ghost.destroy(); } catch (_) {}
            }
            if (this._openFolder?.backdrop)
                this._openFolder.backdrop.opacity = 255;

            if (!d.moved) {
                if (forceNoClick)
                    return;
                // Single click -> launch app on BASE WS4
                this._closeFolderOverlay();
                launchAppOnWorkspace(d.resolved, this._targetWsIndex());
                return;
            }

            this._suppressClickUntilUs = GLib.get_monotonic_time() + 250000;

            // Dropped inside folder -> reorder onto target item index if hovering one
            if (this._isPointInsideOpenFolder(cx, cy)) {
                const items = this._openFolder?.itemActors ?? [];
                let targetIdx = -1;
                for (let i = 0; i < items.length; i++) {
                    const [ix, iy] = items[i].get_transformed_position();
                    const [iw, ih] = items[i].get_transformed_size();
                    if (cx >= ix && cx <= ix + iw && cy >= iy && cy <= iy + ih) {
                        targetIdx = i;
                        break;
                    }
                }
                if (targetIdx >= 0 && targetIdx !== d.index) {
                    this._store.reorderApp(d.groupId, d.index, targetIdx);
                    this._rebuildTiles();
                    this._openFolderOverlay(d.groupId);
                }
                return;
            }

            // Dropped outside folder onto another Group tile -> move shortcut to that group
            const targetGid = this._findGroupTileAtStageCoords(cx, cy, d.groupId);
            if (targetGid) {
                const targetGroup = this._store.getGroup(targetGid);
                this._store.moveApp(d.groupId, targetGid, d.appKey);
                this._syncHiddenAndRefreshDing(true);
                this._rebuildTiles();
                this._openFolderOverlay(d.groupId);
                Main.notify('J_OS Desktop Groups', `Moved "${d.resolved.name}" to "${targetGroup?.name ?? 'group'}"`);
                return;
            }

            // Dropped outside folder onto empty desktop -> remove shortcut & restore standalone icon
            this._store.removeApp(d.groupId, d.appKey);
            this._syncHiddenAndRefreshDing(true);
            this._rebuildTiles();
            this._openFolderOverlay(d.groupId);
            Main.notify('J_OS Desktop Groups', `Removed "${d.resolved.name}" from group (standalone icon restored if on Desktop)`);
        }
    }

    _cancelDrag() {
        const d = this._dragState;
        this._dragState = null;
        this._releasePointerCapture();
        this._clearDropHighlights();
        if (d?.kind === 'group' && d.tile) {
            d.tile.remove_style_class_name('jos-appgrp-dragging');
            if (d.moved)
                d.tile.set_position(d.origX, d.origY);
        }
        if (d?.kind === 'shortcut' && d.ghost) {
            try { d.ghost.destroy(); } catch (_) {}
        }
        if (this._openFolder?.backdrop)
            this._openFolder.backdrop.opacity = 255;
    }

    // ---- Opened Group Folder Overlay (GNOME App-Folder style) ---------------

    _closeFolderOverlay() {
        if (!this._openFolder) return;
        const {backdrop, keyId} = this._openFolder;
        this._openFolder = null;
        if (keyId) {
            try { global.stage.disconnect(keyId); } catch (_) {}
        }
        try { backdrop?.destroy(); } catch (_) {}
    }

    _openFolderOverlay(groupId) {
        this._closeContextMenu();
        this._closeFolderOverlay();
        const group = this._store.getGroup(groupId);
        if (!group) return;

        const m = Main.layoutManager.primaryMonitor;
        const wa = this._workArea();

        // Click-outside translucent scrim (covers primary monitor)
        const backdrop = new St.Widget({
            style_class: 'jos-appgrp-backdrop',
            reactive: true,
            x: m ? m.x : 0,
            y: m ? m.y : 0,
            width: m ? m.width : wa.width,
            height: m ? m.height : wa.height,
        });
        backdrop.connect('button-press-event', (_a, ev) => {
            const [sx, sy] = ev.get_coords();
            if (!this._isPointInsideOpenFolder(sx, sy)) {
                this._closeFolderOverlay();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        const panelW = Math.min(540, Math.max(360, wa.width - 80));
        const panelH = Math.min(440, Math.max(260, wa.height - 90));
        const panel = new St.BoxLayout({
            vertical: true,
            style_class: 'jos-appgrp-popup',
            reactive: true,
            width: panelW,
            height: panelH,
            x: Math.round((wa.x - (m ? m.x : 0)) + (wa.width - panelW) / 2),
            y: Math.round((wa.y - (m ? m.y : 0)) + (wa.height - panelH) / 2),
        });
        const th = this._getTheme?.();
        if (th) {
            panel.set_style(
                `background-color: ${th.widgetBg}; border-color: ${th.accentBorder}; color: ${th.textColor};`
            );
        }

        // Header bar: Group Name + Rename + Add App + Close
        const header = new St.BoxLayout({
            style_class: 'jos-appgrp-popup-header',
            x_expand: true,
        });
        const titleLbl = new St.Label({
            text: group.name,
            style_class: 'jos-appgrp-popup-title',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const renameBtn = new St.Button({
            style_class: 'jos-chip jos-appgrp-hdr-btn',
            label: 'Rename',
            reactive: true,
            can_focus: true,
        });
        renameBtn.connect('clicked', () => this._openRenameGroupDialog(group.id));

        const addBtn = new St.Button({
            style_class: 'jos-chip jos-appgrp-hdr-btn',
            label: '+ Add App',
            reactive: true,
            can_focus: true,
        });
        addBtn.connect('clicked', () => this._openAddAppDialog(group.id));

        const closeBtn = new St.Button({
            style_class: 'jos-chip jos-appgrp-hdr-btn',
            label: '✕',
            reactive: true,
            can_focus: true,
        });
        closeBtn.connect('clicked', () => this._closeFolderOverlay());

        header.add_child(titleLbl);
        header.add_child(renameBtn);
        header.add_child(addBtn);
        header.add_child(closeBtn);
        panel.add_child(header);

        // Scrollable 4-column app grid
        const scroll = new St.ScrollView({
            style_class: 'jos-appgrp-scroll',
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
            x_expand: true,
            y_expand: true,
        });
        const gridHolder = new St.BoxLayout({vertical: true, x_expand: true});
        const itemActors = [];

        if (group.apps.length === 0) {
            const emptyBox = new St.BoxLayout({
                vertical: true,
                style_class: 'jos-appgrp-empty-box',
                x_expand: true,
                y_expand: true,
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.CENTER,
            });
            emptyBox.add_child(new St.Label({
                text: 'This group is empty.\nClick "+ Add App" above to add desktop shortcuts or applications.',
                style_class: 'jos-appgrp-empty-hint',
                x_align: Clutter.ActorAlign.CENTER,
            }));
            gridHolder.add_child(emptyBox);
        } else {
            const cols = 4;
            const gridWidget = new St.Widget({
                layout_manager: new Clutter.GridLayout({
                    row_spacing: 12,
                    column_spacing: 10,
                    column_homogeneous: true,
                }),
                x_expand: true,
                style_class: 'jos-appgrp-grid',
            });
            const gl = gridWidget.layout_manager;

            group.apps.forEach((appRef, idx) => {
                const resolved = resolveAppInfo(appRef);
                const cell = new St.BoxLayout({
                    vertical: true,
                    style_class: 'jos-appgrp-item',
                    reactive: true,
                    can_focus: true,
                    track_hover: true,
                    x_expand: true,
                });
                cell.add_child(new St.Icon({
                    gicon: resolved.gicon,
                    icon_size: 42,
                    x_align: Clutter.ActorAlign.CENTER,
                }));
                const lbl = new St.Label({
                    text: resolved.name,
                    style_class: 'jos-appgrp-item-label',
                    x_align: Clutter.ActorAlign.CENTER,
                });
                lbl.clutter_text.ellipsize = Pango.EllipsizeMode.END;
                cell.add_child(lbl);

                cell.connect('button-press-event', (_a, ev) => {
                    const btn = ev.get_button();
                    if (btn === 3) {
                        this._openShortcutContextMenu(group.id, appRef.key, idx, group.apps.length, resolved, cell);
                        return Clutter.EVENT_STOP;
                    }
                    if (btn === 1) {
                        const [sx, sy] = ev.get_coords();
                        this._cancelDrag();
                        this._dragState = {
                            kind: 'shortcut',
                            groupId: group.id,
                            appKey: appRef.key,
                            index: idx,
                            resolved,
                            startX: sx,
                            startY: sy,
                            pressTimeUs: GLib.get_monotonic_time(),
                            moved: false,
                            ghost: null,
                        };
                        this._acquirePointerCapture();
                        return Clutter.EVENT_STOP;
                    }
                    return Clutter.EVENT_PROPAGATE;
                });

                gl.attach(cell, idx % cols, Math.floor(idx / cols), 1, 1);
                itemActors.push(cell);
            });
            gridHolder.add_child(gridWidget);
        }

        scroll.set_child(gridHolder);
        panel.add_child(scroll);

        const footer = new St.Label({
            text: 'Click to launch  •  Drag to reorder, move to another group, or drag out to remove  •  Right-click for options',
            style_class: 'jos-appgrp-footer-hint',
            x_align: Clutter.ActorAlign.CENTER,
        });
        panel.add_child(footer);

        backdrop.add_child(panel);
        Main.uiGroup.add_child(backdrop);

        const keyId = global.stage.connect('key-press-event', (_s, ev) => {
            if (ev.get_key_symbol() === Clutter.KEY_Escape) {
                this._closeFolderOverlay();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        this._openFolder = {groupId, backdrop, panel, keyId, itemActors};
    }

    // ---- Context Menus ------------------------------------------------------

    _closeContextMenu() {
        const menu = this._activeMenu;
        this._activeMenu = null;
        this._activeMenuManager = null;
        if (!menu) return;
        try { menu.close(false); } catch (_) {}
        // Defer destroy off the PopupMenuItem activate stack so GNOME Shell 50
        // finishes closing the item before it is disposed.
        GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            try { menu.destroy(); } catch (_) {}
            return GLib.SOURCE_REMOVE;
        });
    }

    _createMenu(sourceActor, side = St.Side.TOP) {
        this._closeContextMenu();
        const menu = new PopupMenu.PopupMenu(sourceActor, 0.5, side);
        menu.actor.add_style_class_name('jos-gear-menu');
        Main.uiGroup.add_child(menu.actor);
        const mgr = new PopupMenu.PopupMenuManager(sourceActor);
        mgr.addMenu(menu);
        this._activeMenu = menu;
        this._activeMenuManager = mgr;
        return menu;
    }

    _openLauncherChipMenu() {
        const menu = this._createMenu(this._createChip, St.Side.TOP);
        menu.addAction('Create Group…', () => this._openCreateGroupDialog());
        menu.addAction('Auto-Arrange Groups', () => {
            this._store.autoArrange(this._workArea());
            this._rebuildTiles();
        });
        if (this._onDisableFeature) {
            menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
            menu.addAction('Disable Desktop App Groups (WS4)', () => this._onDisableFeature());
        }
        menu.open(true);
    }

    _openGroupContextMenu(groupId, tileActor) {
        const group = this._store.getGroup(groupId);
        if (!group) return;
        const menu = this._createMenu(tileActor, St.Side.TOP);
        menu.addAction('Open Group', () => this._openFolderOverlay(groupId));
        menu.addAction('Add Application…', () => this._openAddAppDialog(groupId));

        // Quick submenu for existing ~/Desktop/*.desktop shortcuts
        const deskShortcuts = listDesktopDirShortcuts();
        if (deskShortcuts.length > 0) {
            const sub = new PopupMenu.PopupSubMenuMenuItem('Add Desktop Shortcut');
            const existingKeys = new Set(group.apps.map(a => a.key));
            let addedAny = false;
            for (const sc of deskShortcuts) {
                if (existingKeys.has(sc.key)) continue;
                addedAny = true;
                sub.menu.addAction(sc.name, () => {
                    this._store.addApp(groupId, sc);
                    this._syncHiddenAndRefreshDing(true);
                    this._rebuildTiles();
                });
            }
            if (!addedAny) {
                sub.menu.addMenuItem(new PopupMenu.PopupMenuItem('All ~/Desktop shortcuts already added', {reactive: false}));
            }
            menu.addMenuItem(sub);
        }

        menu.addAction('Rename Group…', () => this._openRenameGroupDialog(groupId));
        menu.addAction('Create New Group…', () => this._openCreateGroupDialog());
        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        menu.addAction('Delete Group…', () => this._openDeleteGroupDialog(groupId));
        menu.open(true);
    }

    _openShortcutContextMenu(groupId, appKey, index, totalCount, resolved, cellActor) {
        const menu = this._createMenu(cellActor, St.Side.BOTTOM);
        menu.addAction(`Launch ${resolved.name}`, () => {
            this._closeFolderOverlay();
            launchAppOnWorkspace(resolved, this._targetWsIndex());
        });

        if (index > 0) {
            menu.addAction('Move Left', () => {
                this._store.reorderApp(groupId, index, index - 1);
                this._rebuildTiles();
                this._openFolderOverlay(groupId);
            });
        }
        if (index + 1 < totalCount) {
            menu.addAction('Move Right', () => {
                this._store.reorderApp(groupId, index, index + 1);
                this._rebuildTiles();
                this._openFolderOverlay(groupId);
            });
        }

        const otherGroups = this._store.getGroups().filter(g => g.id !== groupId);
        if (otherGroups.length > 0) {
            const moveSub = new PopupMenu.PopupSubMenuMenuItem('Move to Group');
            for (const og of otherGroups) {
                moveSub.menu.addAction(og.name, () => {
                    this._store.moveApp(groupId, og.id, appKey);
                    this._syncHiddenAndRefreshDing(true);
                    this._rebuildTiles();
                    this._openFolderOverlay(groupId);
                });
            }
            menu.addMenuItem(moveSub);
        }

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        menu.addAction('Remove from Group', () => {
            this._store.removeApp(groupId, appKey);
            this._syncHiddenAndRefreshDing(true);
            this._rebuildTiles();
            this._openFolderOverlay(groupId);
        });
        menu.open(true);
    }

    // ---- Native GNOME Shell Modal Dialogs (Create / Rename / Delete / Add App)

    _openNamePromptDialog({title, hint, initialValue, confirmLabel, onConfirm}) {
        const dlg = new ModalDialog.ModalDialog({styleClass: 'jos-appgrp-modal'});
        const box = new St.BoxLayout({vertical: true, style_class: 'jos-modal-box'});
        box.add_child(new St.Label({text: title, style_class: 'jos-modal-title'}));
        if (hint)
            box.add_child(new St.Label({text: hint, style_class: 'jos-appgrp-modal-hint'}));

        const entry = new St.Entry({
            text: initialValue || '',
            hint_text: 'Group name (e.g. Media, Dev Tools, Web Apps)',
            can_focus: true,
            style_class: 'jos-modal-entry',
        });
        box.add_child(entry);
        dlg.contentLayout.add_child(box);

        const submit = () => {
            const val = entry.get_text().trim();
            if (!val) return;
            dlg.close();
            onConfirm(val);
        };
        entry.clutter_text.connect('activate', submit);

        dlg.setButtons([
            {label: 'Cancel', action: () => dlg.close(), key: Clutter.KEY_Escape},
            {label: confirmLabel, action: submit, default: true},
        ]);
        dlg.open();
        GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            try { entry.grab_key_focus(); } catch (_) {}
            return GLib.SOURCE_REMOVE;
        });
    }

    _openCreateGroupDialog() {
        const nextNum = this._store.getGroups().length + 1;
        this._openNamePromptDialog({
            title: 'Create Desktop Application Group',
            hint: 'Creates a named app group on BASE Workspace 4 only.',
            initialValue: `App Group ${nextNum}`,
            confirmLabel: 'Create Group',
            onConfirm: name => {
                const created = this._store.createGroup(name, this._workArea());
                this._rebuildTiles();
                this._openFolderOverlay(created.id);
            },
        });
    }

    _openRenameGroupDialog(groupId) {
        const g = this._store.getGroup(groupId);
        if (!g) return;
        const wasOpen = this._openFolder?.groupId === groupId;
        this._openNamePromptDialog({
            title: 'Rename Application Group',
            hint: '',
            initialValue: g.name,
            confirmLabel: 'Rename',
            onConfirm: newName => {
                this._store.renameGroup(groupId, newName);
                this._rebuildTiles();
                if (wasOpen)
                    this._openFolderOverlay(groupId);
            },
        });
    }

    _openDeleteGroupDialog(groupId) {
        const g = this._store.getGroup(groupId);
        if (!g) return;
        const dlg = new ModalDialog.ModalDialog({styleClass: 'jos-appgrp-modal'});
        const box = new St.BoxLayout({vertical: true, style_class: 'jos-modal-box'});
        box.add_child(new St.Label({text: `Delete "${g.name}"?`, style_class: 'jos-modal-title'}));
        box.add_child(new St.Label({
            text: 'Only the desktop group container will be removed.\nYour installed applications and ~/Desktop shortcuts will NOT be deleted.',
            style_class: 'jos-appgrp-modal-hint',
        }));
        dlg.contentLayout.add_child(box);
        dlg.setButtons([
            {label: 'Cancel', action: () => dlg.close(), key: Clutter.KEY_Escape},
            {
                label: 'Delete Group',
                action: () => {
                    dlg.close();
                    if (this._openFolder?.groupId === groupId)
                        this._closeFolderOverlay();
                    this._store.deleteGroup(groupId);
                    this._syncHiddenAndRefreshDing(true);
                    this._rebuildTiles();
                },
            },
        ]);
        dlg.open();
    }

    _openAddAppDialog(groupId) {
        const group = this._store.getGroup(groupId);
        if (!group) return;
        const wasOpen = this._openFolder?.groupId === groupId;
        if (wasOpen)
            this._closeFolderOverlay();

        const catalog = [...listDesktopDirShortcuts(), ...listInstalledApplications()];
        const dlg = new ModalDialog.ModalDialog({styleClass: 'jos-appgrp-modal'});
        const box = new St.BoxLayout({vertical: true, style_class: 'jos-modal-box'});
        box.add_child(new St.Label({text: `Add Applications to "${group.name}"`, style_class: 'jos-modal-title'}));

        const searchEntry = new St.Entry({
            hint_text: 'Search ~/Desktop shortcuts and installed applications…',
            can_focus: true,
            style_class: 'jos-modal-entry',
        });
        box.add_child(searchEntry);

        const scroll = new St.ScrollView({
            style_class: 'jos-appgrp-picker-scroll',
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
        });
        const listBox = new St.BoxLayout({vertical: true, style_class: 'jos-appgrp-picker-list', x_expand: true});
        scroll.set_child(listBox);
        box.add_child(scroll);
        dlg.contentLayout.add_child(box);

        const renderList = () => {
            listBox.destroy_all_children();
            const cur = this._store.getGroup(groupId);
            const present = new Set((cur?.apps ?? []).map(a => a.key));
            const q = searchEntry.get_text().trim().toLowerCase();
            const filtered = q
                ? catalog.filter(c => c.name.toLowerCase().includes(q) || c.desktopId.toLowerCase().includes(q))
                : catalog;

            for (const item of filtered.slice(0, 80)) {
                const inGroup = present.has(item.key);
                const rowBtn = new St.Button({
                    style_class: inGroup ? 'jos-appgrp-picker-row added' : 'jos-appgrp-picker-row',
                    reactive: true,
                    can_focus: true,
                    x_expand: true,
                });
                const rowBox = new St.BoxLayout({x_expand: true, style_class: 'jos-appgrp-picker-row-box'});
                rowBox.add_child(new St.Icon({gicon: item.gicon, icon_size: 24}));
                const nameLbl = new St.Label({
                    text: item.name,
                    x_expand: true,
                    y_align: Clutter.ActorAlign.CENTER,
                    style_class: 'jos-appgrp-picker-name',
                });
                nameLbl.clutter_text.ellipsize = Pango.EllipsizeMode.END;
                rowBox.add_child(nameLbl);
                rowBox.add_child(new St.Label({
                    text: inGroup ? '✓ Added' : item.badge,
                    y_align: Clutter.ActorAlign.CENTER,
                    style_class: inGroup ? 'jos-appgrp-picker-tag added' : 'jos-appgrp-picker-tag',
                }));
                rowBtn.set_child(rowBox);

                rowBtn.connect('clicked', () => {
                    if (inGroup)
                        this._store.removeApp(groupId, item.key);
                    else
                        this._store.addApp(groupId, item);
                    this._syncHiddenAndRefreshDing(true);
                    this._rebuildTiles();
                    renderList();
                });
                listBox.add_child(rowBtn);
            }
            if (listBox.get_n_children() === 0) {
                listBox.add_child(new St.Label({
                    text: 'No matching applications found.',
                    style_class: 'jos-appgrp-empty-hint',
                }));
            }
        };

        searchEntry.clutter_text.connect('text-changed', renderList);
        renderList();

        dlg.setButtons([
            {
                label: 'Done',
                default: true,
                key: Clutter.KEY_Escape,
                action: () => {
                    dlg.close();
                    this._rebuildTiles();
                    this._openFolderOverlay(groupId);
                },
            },
        ]);
        dlg.open();
        GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            try { searchEntry.grab_key_focus(); } catch (_) {}
            return GLib.SOURCE_REMOVE;
        });
    }

    // ---- Cleanup ------------------------------------------------------------

    /**
     * @param {boolean} restoreDesktopIcons  true when feature is explicitly disabled so
     *                                       all standalone ~/Desktop icons are unhidden;
     *                                       false on normal shell shutdown/restart so hidden
     *                                       state persists across reboots.
     */
    destroy(restoreDesktopIcons = false) {
        if (this._destroyed) return;
        this._destroyed = true;
        this._cancelDrag();
        this._cancelExternalDnd();
        this._closeContextMenu();
        this._closeFolderOverlay();
        if (this._dingQuickRefreshId) {
            try { GLib.source_remove(this._dingQuickRefreshId); } catch (_) {}
            this._dingQuickRefreshId = 0;
        }
        if (this._dingRefreshId) {
            try { GLib.source_remove(this._dingRefreshId); } catch (_) {}
            this._dingRefreshId = 0;
        }
        if (restoreDesktopIcons) {
            this._store.syncHiddenDesktopIcons(false);
            this._pokeDingDirectoryMonitor();
        }
        if (this._restackIdleId) {
            try { GLib.source_remove(this._restackIdleId); } catch (_) {}
            this._restackIdleId = 0;
        }
        if (this._restackedId) {
            try { global.display.disconnect(this._restackedId); } catch (_) {}
            this._restackedId = 0;
        }
        if (this._winCreatedId) {
            try { global.display.disconnect(this._winCreatedId); } catch (_) {}
            this._winCreatedId = 0;
        }
        if (this._overviewShowId) {
            try { Main.overview.disconnect(this._overviewShowId); } catch (_) {}
            this._overviewShowId = 0;
        }
        if (this._overviewHideId) {
            try { Main.overview.disconnect(this._overviewHideId); } catch (_) {}
            this._overviewHideId = 0;
        }
        if (this._selOwnerChangedId && this._selection) {
            try { this._selection.disconnect(this._selOwnerChangedId); } catch (_) {}
            this._selOwnerChangedId = 0;
        }
        if (this._metaDnd) {
            if (this._dndEnterId) {
                try { this._metaDnd.disconnect(this._dndEnterId); } catch (_) {}
                this._dndEnterId = 0;
            }
            if (this._dndPosId) {
                try { this._metaDnd.disconnect(this._dndPosId); } catch (_) {}
                this._dndPosId = 0;
            }
            if (this._dndLeaveId) {
                try { this._metaDnd.disconnect(this._dndLeaveId); } catch (_) {}
                this._dndLeaveId = 0;
            }
        }
        if (this._dragEventActor) {
            if (this._dragEventId) {
                try { this._dragEventActor.disconnect(this._dragEventId); } catch (_) {}
                this._dragEventId = 0;
            }
            try { this._dragEventActor.destroy(); } catch (_) {}
            this._dragEventActor = null;
        }
        this._tileWidgets.clear();
        if (this._layer) {
            try { this._layer.destroy(); } catch (_) {}
            this._layer = null;
        }
    }
}
