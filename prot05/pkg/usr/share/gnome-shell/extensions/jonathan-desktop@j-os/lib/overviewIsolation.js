// Activities Overview, Workspace Thumbnails, and Alt+Tab desktop isolation for J_OS.
//
// Filters GNOME Shell 50's:
//  - Workspace._isOverviewWindow(metaWin)
//  - WorkspaceThumbnail._isOverviewWindow(winActor)   (extracts winActor.get_meta_window())
//  - AltTab.WindowSwitcherPopup._getWindowList()
//  - AltTab.WindowCyclerPopup._getWindows()
//  - AltTab.GroupCyclerPopup._getWindows()
//  - AltTab.AppSwitcherPopup.show()                   (filters cachedWindows & removes empty icons)
//
// Ensures pressing the Activities hot corner / Super / Alt+Tab only displays
// windows belonging to the currently active J_OS desktop (BASE vs PULSE),
// hiding inactive-desktop webapps even if one stays alive in the background
// to stream music/media.

import * as AltTab from 'resource:///org/gnome/shell/ui/altTab.js';
import * as Workspace from 'resource:///org/gnome/shell/ui/workspace.js';
import * as WorkspaceThumbnail from 'resource:///org/gnome/shell/ui/workspaceThumbnail.js';

export class OverviewDesktopIsolation {
    /**
     * @param {object} opts
     * @param {(metaWin: Meta.Window) => boolean} opts.shouldHideInOverview
     */
    constructor({shouldHideInOverview, shouldHideFromGridAndSwitcher = null}) {
        this._shouldHide = shouldHideInOverview;
        this._shouldHideGrid = shouldHideFromGridAndSwitcher;
        this._patches = [];
        this._destroyed = false;

        const self = this;
        const hideCheck = metaWin => {
            if (self._destroyed || !metaWin) return false;
            try {
                return Boolean(self._shouldHide?.(metaWin));
            } catch (_) {
                return false;
            }
        };
        const hideGridOrSwitcher = metaWin => {
            if (hideCheck(metaWin)) return true;
            if (self._destroyed || !metaWin || !self._shouldHideGrid) return false;
            try {
                return Boolean(self._shouldHideGrid(metaWin));
            } catch (_) {
                return false;
            }
        };

        // 1. Activities Overview main window grid (`metaWin` is Meta.Window)
        this._patch(Workspace.Workspace?.prototype, '_isOverviewWindow', orig => function (metaWin) {
            if (!orig.call(this, metaWin))
                return false;
            return !hideGridOrSwitcher(metaWin);
        });

        // 2. Activities Overview top workspace thumbnails (`win` is Meta.WindowActor!)
        this._patch(WorkspaceThumbnail.WorkspaceThumbnail?.prototype, '_isOverviewWindow', orig => function (win) {
            if (!orig.call(this, win))
                return false;
            const metaWin = win?.get_meta_window ? win.get_meta_window() : win;
            return !hideCheck(metaWin);
        });

        // 3. Alt+Tab Window Switcher (`switch-windows`)
        this._patch(AltTab.WindowSwitcherPopup?.prototype, '_getWindowList', orig => function (...args) {
            const list = orig.call(this, ...args) ?? [];
            return list.filter(w => !hideGridOrSwitcher(w));
        });

        // 4. Alt+Esc Window Cycler (`cycle-windows`)
        this._patch(AltTab.WindowCyclerPopup?.prototype, '_getWindows', orig => function (...args) {
            const list = orig.call(this, ...args) ?? [];
            return list.filter(w => !hideGridOrSwitcher(w));
        });

        // 5. Alt+~ Same-app Group Cycler (`cycle-group`)
        this._patch(AltTab.GroupCyclerPopup?.prototype, '_getWindows', orig => function (...args) {
            const list = orig.call(this, ...args) ?? [];
            return list.filter(w => !hideGridOrSwitcher(w));
        });

        // 6. Alt+Tab App Switcher (`switch-applications`)
        this._patch(AltTab.AppSwitcherPopup?.prototype, 'show', orig => function (...args) {
            if (!self._destroyed && this._switcherList && Array.isArray(this._items)) {
                try {
                    const toRemove = [];
                    for (let i = 0; i < this._items.length; i++) {
                        const icon = this._items[i];
                        if (!Array.isArray(icon?.cachedWindows)) continue;
                        icon.cachedWindows = icon.cachedWindows.filter(w => !hideGridOrSwitcher(w));
                        if (icon.cachedWindows.length === 0) {
                            toRemove.push(icon.app);
                        } else if (icon.cachedWindows.length === 1 && this._switcherList._arrows?.[i]) {
                            this._switcherList._arrows[i].hide();
                        }
                    }
                    for (const app of toRemove)
                        this._switcherList._removeIcon?.(app);
                    this._items = this._switcherList.icons;
                } catch (_) { /* fall back to default */ }
            }
            return orig.call(this, ...args);
        });
    }

    _patch(proto, methodName, wrapperFactory) {
        if (!proto || typeof proto[methodName] !== 'function')
            return;
        const orig = proto[methodName];
        proto[methodName] = wrapperFactory(orig);
        this._patches.push({proto, methodName, orig});
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        for (const {proto, methodName, orig} of this._patches) {
            try {
                proto[methodName] = orig;
            } catch (_) { /* ignore */ }
        }
        this._patches = [];
    }
}
