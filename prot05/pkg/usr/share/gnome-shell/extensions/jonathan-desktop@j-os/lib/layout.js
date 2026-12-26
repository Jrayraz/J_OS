// J_OS layout engine (prot04).
//
// All geometry is computed in absolute stage (logical) coordinates from the
// *current* work area every time it is called, so it is safe to call again
// whenever monitors, struts, or the dock change.
//
// Screen split:
//   top part    = four cards + pinned center app (the "content area")
//   bottom band = symmetrical 3-zone desktop background strip (falls behind app windows):
//                   * bottom-left   : Desktop Selection switcher (|BASE| |2| |3| |4|)
//                   * bottom-center : J_OS Control Center (Memory / Network / Debugger)
//                   * bottom-right  : Clock & Calendar widget
//   bottom edge = vitals rail (its own strut, excluded from work area)

import Gio from 'gi://Gio';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const DOCK_SCHEMA = 'org.gnome.shell.extensions.dash-to-dock';

export const MARGIN = 24;
export const GAP = 20;
const SWITCHER_MIN_H = 44;
const SWITCHER_MAX_H = 56;
const CONTROL_CENTER_MIN_H = 86;
const CONTROL_CENTER_MAX_H = 112;
const CLOCK_MIN_H = 112;
const CLOCK_MAX_H = 156;
const BOTTOM_ROW_TOP_GAP = 14;

export function getDockSettings() {
    const source = Gio.SettingsSchemaSource.get_default();
    const schema = source?.lookup(DOCK_SCHEMA, true);
    return schema ? new Gio.Settings({settings_schema: schema}) : null;
}

function findDockActor() {
    try {
        return Main.layoutManager.uiGroup?.get_children()
            .find(child => child.name === 'dashtodockContainer') ?? null;
    } catch (_) {
        return null;
    }
}

export function dockReserve(dockSettings) {
    const none = {left: 0, right: 0, top: 0, bottom: 0};
    if (!dockSettings) return none;
    const actor = findDockActor();
    if (!actor) return none;
    if (dockSettings.get_boolean('dock-fixed')) return none;

    const position = dockSettings.get_string('dock-position');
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
    const primaryIdx = Main.layoutManager.primaryIndex;
    if (primaryIdx < 0) return null;
    const work = Main.layoutManager.getWorkAreaForMonitor(primaryIdx);
    if (!work) return null;
    const reserve = dockReserve(dockSettings);

    const left = work.x + MARGIN + reserve.left;
    const right = work.x + work.width - MARGIN - reserve.right;
    const top = work.y + GAP + reserve.top;
    const workBottom = work.y + work.height - reserve.bottom;

    // Reserve enough bottom room inside the workarea so the bottom-row widgets
    // never overflow onto the bottom VitalsBar even at contentPercent = 95..100%.
    const maxContentBottom = workBottom - GAP - CLOCK_MIN_H - BOTTOM_ROW_TOP_GAP;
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
    const reservedY = cardsBottom + BOTTOM_ROW_TOP_GAP;
    const reservedH = Math.max(0, workBottom - reservedY);
    const bottomAnchor = workBottom - GAP;

    // 1. Bottom-left Desktop Selection frame (symmetric with topLeft / bottomLeft)
    const switcherH = Math.min(SWITCHER_MAX_H, Math.max(SWITCHER_MIN_H, reservedH - GAP));
    const switcherY = Math.min(workBottom - switcherH - 4, Math.max(reservedY, bottomAnchor - switcherH));

    // 2. Bottom-right Clock & Calendar widget (symmetric with topRight / bottomRight)
    const clockH = Math.min(CLOCK_MAX_H, Math.max(CLOCK_MIN_H, reservedH - GAP));
    const clockY = Math.min(workBottom - clockH - 4, Math.max(reservedY, bottomAnchor - clockH));

    // 3. Bottom-center J_OS Control Center widget (symmetric between left switcher & right clock)
    const ccMaxW = Math.min(centerW, 680);
    const ccX = Math.round(centerX + (centerW - ccMaxW) / 2);
    const ccH = Math.min(CONTROL_CENTER_MAX_H, Math.max(CONTROL_CENTER_MIN_H, reservedH - GAP));
    const ccY = Math.min(workBottom - ccH - 4, Math.max(reservedY, bottomAnchor - ccH));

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
            controlCenter: {x: ccX, y: ccY, width: ccMaxW, height: ccH},
            clockCalendar: {x: rightX, y: clockY, width: cardW, height: clockH},
        },
        reserved: {
            x: left,
            y: reservedY,
            width: availW,
            height: reservedH,
        },
    };
}
