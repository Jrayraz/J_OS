// J_OS layout engine.
//
// All geometry is computed in absolute stage (logical) coordinates from the
// *current* work area every time it is called, so it is safe to call again
// whenever monitors, struts, or the dock change.
//
// Screen split:
//   top part    = four cards + pinned center app (the "content area")
//   bottom part = reserved / intentionally blank (content-height-percent)
//                 + bottom-left Desktop Selection switcher (guaranteed inside workarea)
//   bottom edge = vitals rail (its own strut, so it is already excluded
//                 from the work area once it has been added)

import Gio from 'gi://Gio';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const DOCK_SCHEMA = 'org.gnome.shell.extensions.dash-to-dock';

export const MARGIN = 24;
export const GAP = 20;
const SWITCHER_MIN_H = 40;
const SWITCHER_MAX_H = 54;
const SWITCHER_TOP_GAP = 12;

export function getDockSettings() {
    const source = Gio.SettingsSchemaSource.get_default();
    const schema = source?.lookup(DOCK_SCHEMA, true);
    return schema ? new Gio.Settings({settings_schema: schema}) : null;
}

function findDockActor() {
    // Ubuntu Dock / Dash-to-Dock names its chrome container like this.
    try {
        return Main.layoutManager.uiGroup?.get_children()
            .find(child => child.name === 'dashtodockContainer') ?? null;
    } catch (_) {
        return null;
    }
}

// How much space to keep free for a dock that does NOT reserve a strut
// (autohide / intellihide). A fixed dock already shrinks the work area.
export function dockReserve(dockSettings) {
    const none = {left: 0, right: 0, top: 0, bottom: 0};
    if (!dockSettings) return none;
    const actor = findDockActor();
    if (!actor) return none;                      // dock extension not running
    if (dockSettings.get_boolean('dock-fixed')) return none;

    const position = dockSettings.get_string('dock-position'); // 'TOP', 'RIGHT', 'BOTTOM', 'LEFT'
    const fallbackSize = Math.max(36, Math.min(200, (dockSettings.get_int('dash-max-icon-size') || 40) + 28));
    let size = (position === 'TOP' || position === 'BOTTOM') ? actor.height : actor.width;
    if (!size || size < 36 || size > 400)
        size = fallbackSize;

    if (position === 'RIGHT') return {left: 0, right: size, top: 0, bottom: 0};
    if (position === 'LEFT') return {left: size, right: 0, top: 0, bottom: 0};
    if (position === 'TOP') return {left: 0, right: 0, top: size, bottom: 0};
    if (position === 'BOTTOM') return {left: 0, right: 0, top: 0, bottom: size};
    return none;
}

export function computeLayout({contentPercent = 67, dockSettings = null} = {}) {
    const monitor = Main.layoutManager.primaryMonitor;
    if (!monitor) return null;
    const work = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
    const reserve = dockReserve(dockSettings);

    const left = work.x + MARGIN + reserve.left;
    const right = work.x + work.width - MARGIN - reserve.right;
    const top = work.y + GAP + reserve.top;
    const workBottom = work.y + work.height - reserve.bottom;

    // Always reserve enough bottom room inside the workarea so DesktopSwitcherWidget
    // never overflows onto the bottom VitalsBar even at contentPercent = 95..100%.
    const maxContentBottom = workBottom - GAP - SWITCHER_MIN_H - SWITCHER_TOP_GAP;
    const screenLimit = monitor.y + Math.round(monitor.height * contentPercent / 100);
    const bottom = Math.min(screenLimit, maxContentBottom);

    const availH = Math.max(120, maxContentBottom - top);
    const contentH = Math.min(availH, Math.max(220, bottom - top));
    const availW = Math.max(300, right - left);

    const cardW = Math.round(Math.min(640, Math.max(180, availW * 0.24), (availW - GAP * 2) / 3));
    const cardH = Math.max(80, Math.floor((contentH - GAP) / 2));
    const rightX = left + availW - cardW;
    const bottomY = top + cardH + GAP;

    const centerX = left + cardW + GAP;
    const centerW = Math.max(120, rightX - GAP - centerX);

    const cardsBottom = bottomY + cardH;
    const reservedY = cardsBottom + GAP;
    const reservedH = Math.max(0, workBottom - reservedY);

    // Bottom-left Desktop Selection frame: symmetric in x and width with topLeft / bottomLeft,
    // strictly clamped within [cardsBottom + SWITCHER_TOP_GAP, workBottom - SWITCHER_MIN_H].
    const switcherH = Math.min(SWITCHER_MAX_H, Math.max(SWITCHER_MIN_H, reservedH - GAP));
    const idealSwitcherY = workBottom - GAP - switcherH;
    const minSwitcherY = cardsBottom + SWITCHER_TOP_GAP;
    const maxSwitcherY = workBottom - switcherH - 4;
    const switcherY = Math.min(maxSwitcherY, Math.max(minSwitcherY, idealSwitcherY));

    return {
        monitor: {x: monitor.x, y: monitor.y, width: monitor.width, height: monitor.height},
        work: {x: work.x, y: work.y, width: work.width, height: work.height},
        slots: {
            topLeft: {x: left, y: top, width: cardW, height: cardH},
            bottomLeft: {x: left, y: bottomY, width: cardW, height: cardH},
            topRight: {x: rightX, y: top, width: cardW, height: cardH},
            bottomRight: {x: rightX, y: bottomY, width: cardW, height: cardH},
            center: {x: centerX, y: top, width: centerW, height: cardH * 2 + GAP},
            desktopSwitcher: {x: left, y: switcherY, width: cardW, height: switcherH},
        },
        // The intentionally blank bottom region, for future layers.
        reserved: {
            x: left,
            y: reservedY,
            width: availW,
            height: reservedH,
        },
    };
}
