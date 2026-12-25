// Dynamic, per-device display resolution & scale optimizer for J_OS Desktop.
//
// Queries Mutter's `org.gnome.Mutter.DisplayConfig` D-Bus API asynchronously
// (never blocking GNOME Shell's main thread), inspects each connected display's
// hardware-advertised modes, EDID properties, and device RAM, verifies any
// proposed mode via Mutter's `method = 0 (VERIFY)` check first, and applies it
// with `method = 1 (TEMPORARY)` BEFORE J_OS lays out cards and webapps.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const BUS_NAME = 'org.gnome.Mutter.DisplayConfig';
const OBJ_PATH = '/org/gnome/Mutter/DisplayConfig';
const IFACE_NAME = 'org.gnome.Mutter.DisplayConfig';

const VIRTUAL_CONNECTOR_RE = /^(Virtual|qxl|bochs|virtio)/i;
const VIRTUAL_VENDOR_RE = /^(RHT|QXL|BOCHS|VMW|VBOX|MSFT|QEMU|virtio|Red Hat)/i;

function readDeviceRamGiB() {
    try {
        const [ok, bytes] = GLib.file_get_contents('/proc/meminfo');
        if (!ok) return 4.0;
        const text = new TextDecoder().decode(bytes);
        const m = text.match(/^MemTotal:\s+(\d+)\s+kB/m);
        if (m) return Number(m[1]) / (1024 * 1024);
    } catch (_) { /* ignore */ }
    return 4.0;
}

function isVirtualMonitor(connector, vendor, product, monProps, modes) {
    if (VIRTUAL_CONNECTOR_RE.test(connector)) return true;
    if (VIRTUAL_VENDOR_RE.test(vendor) || VIRTUAL_VENDOR_RE.test(product)) return true;
    const builtin = Boolean(monProps?.['is-builtin']?.unpack?.() ?? monProps?.['is-builtin']);
    if (builtin) return false;
    const wMm = Number(monProps?.['width-mm']?.unpack?.() ?? monProps?.['width-mm'] ?? -1);
    const hMm = Number(monProps?.['height-mm']?.unpack?.() ?? monProps?.['height-mm'] ?? -1);
    const pref = modes.find(m => m.isPreferred);
    if (wMm === 0 && hMm === 0 && (!pref || pref.width < 1440))
        return true;
    return false;
}

function parseMode(rawMode) {
    const [id, width, height, rate, preferredScale, supportedScales, props] = rawMode;
    const unpackBool = k => {
        const v = props?.[k];
        if (v === undefined || v === null) return false;
        return typeof v.unpack === 'function' ? Boolean(v.unpack()) : Boolean(v);
    };
    return {
        id: String(id),
        width: Number(width),
        height: Number(height),
        rate: Number(rate),
        preferredScale: Number(preferredScale) || 1.0,
        supportedScales: (supportedScales ?? [1.0]).map(Number).filter(s => s > 0),
        isCurrent: unpackBool('is-current'),
        isPreferred: unpackBool('is-preferred'),
        isInterlaced: unpackBool('is-interlaced'),
    };
}

export function pickBestModeAndScale(monitorInfo, currentScale, ramGiB) {
    const {connector, vendor, product, modes, props} = monitorInfo;
    if (!modes.length) return null;

    const currentMode = modes.find(m => m.isCurrent) ?? modes[0];
    const virtual = isVirtualMonitor(connector, vendor, product, props, modes);

    // Filter out interlaced or out-of-range refresh modes when standard progressive modes exist
    let candidates = modes.filter(m => !m.isInterlaced && m.rate >= 47.0 && m.rate <= 145.0);
    if (!candidates.length) candidates = [...modes];

    let chosen = currentMode;

    if (virtual) {
        // Respect user-resized comfortable VM displays (e.g. 1600x900 .. 2560x1600)
        const curArea = currentMode.width * currentMode.height;
        if (currentMode.width >= 1600 && currentMode.height >= 900 && curArea <= 2560 * 1600) {
            chosen = currentMode;
        } else {
            // Dynamically cap virtual GPU framebuffers based on device RAM so low-RAM VMs stay fast
            const maxW = ramGiB < 2.6 ? 1680 : 1920;
            const maxH = ramGiB < 2.6 ? 1050 : 1200;
            const safe = candidates.filter(m =>
                m.width >= 1280 && m.height >= 768 && m.width <= maxW && m.height <= maxH);
            const pool = safe.length ? safe : candidates.filter(m => m.width <= maxW && m.height <= maxH);
            const preferredTargets = [
                [1920, 1080],
                [1920, 1200],
                [1680, 1050],
                [1600, 900],
                [1440, 900],
                [1366, 768],
                [1280, 800],
            ];
            let matched = null;
            for (const [tw, th] of preferredTargets) {
                const sameRes = pool.filter(m => m.width === tw && m.height === th);
                if (sameRes.length) {
                    sameRes.sort((a, b) => Math.abs(a.rate - 60.0) - Math.abs(b.rate - 60.0));
                    matched = sameRes[0];
                    break;
                }
            }
            if (!matched && pool.length) {
                pool.sort((a, b) => (b.width * b.height - a.width * a.height) ||
                    (Math.abs(a.rate - 60.0) - Math.abs(b.rate - 60.0)));
                matched = pool[0];
            }
            if (matched) chosen = matched;
        }
    } else {
        // Physical panel / external monitor: trust hardware EDID native preferred resolution
        const preferred = candidates.filter(m => m.isPreferred);
        if (preferred.length) {
            // If current mode is already at native preferred width/height, keep its refresh rate
            const curAtPref = preferred.find(m => m.id === currentMode.id);
            if (curAtPref) {
                chosen = curAtPref;
            } else {
                preferred.sort((a, b) =>
                    (b.width * b.height - a.width * a.height) ||
                    (Math.abs(a.rate - 60.0) - Math.abs(b.rate - 60.0)));
                chosen = preferred[0];
            }
        } else {
            // EDID without preferred flag: pick highest safe resolution near 60Hz
            const sorted = [...candidates].sort((a, b) =>
                (b.width * b.height - a.width * a.height) ||
                (Math.abs(a.rate - 60.0) - Math.abs(b.rate - 60.0)));
            chosen = sorted[0];
        }
    }

    // Choose optimal scale from hardware/Mutter-validated supportedScales
    const scales = chosen.supportedScales.length ? chosen.supportedScales : [1.0];
    let bestScale = currentScale || 1.0;
    const near = (a, b) => Math.abs(a - b) < 0.02;

    if (virtual && chosen.width <= 1920 && chosen.height <= 1200) {
        bestScale = scales.find(s => near(s, 1.0)) ?? scales[0];
    } else {
        // Respect any valid user-selected scale on physical displays as long as the
        // resulting logical workspace is genuinely usable (>= 1024x600). Never override
        // explicit 1.5x on 1080p or 1.0x on 4K displays chosen in GNOME Settings.
        const curSupported = scales.find(s => near(s, currentScale));
        const curLw = chosen.width / (curSupported ?? 1.0);
        const curLh = chosen.height / (curSupported ?? 1.0);

        if (curSupported && curLw >= 1024 && curLh >= 600) {
            bestScale = curSupported;
        } else if (chosen.width <= 1920 && chosen.height <= 1200 && scales.some(s => near(s, 1.0))) {
            bestScale = 1.0;
        } else {
            // HiDPI fallback when current scale is unusable: pick closest to preferredScale keeping >= 1440x810
            const comfortable = scales.filter(s => {
                const lw = chosen.width / s;
                const lh = chosen.height / s;
                return lw >= 1440 && lh >= 810 && lw <= 2560;
            });
            const pool = comfortable.length ? comfortable : scales;
            pool.sort((a, b) => Math.abs(a - chosen.preferredScale) - Math.abs(b - chosen.preferredScale));
            bestScale = pool[0];
        }
    }

    return {mode: chosen, scale: bestScale, currentMode, virtual};
}

/**
 * Dynamically inspects all connected displays and applies optimal safe resolution
 * & scale if the current mode is suboptimal/cramped. Invokes `onDone(changed)` when complete.
 */
export function ensureOptimalDisplay(onDone = null) {
    const finish = changed => {
        try { onDone?.(changed); } catch (_) { /* ignore */ }
    };

    try {
        Gio.DBus.session.call(
            BUS_NAME,
            OBJ_PATH,
            IFACE_NAME,
            'GetCurrentState',
            null,
            null,
            Gio.DBusCallFlags.NONE,
            4000,
            null,
            (conn, res) => {
                let unpacked;
                try {
                    const reply = conn.call_finish(res);
                    unpacked = reply.deepUnpack();
                } catch (e) {
                    console.warn(`[JonathanDesktop] DisplayConfig GetCurrentState skipped: ${e.message}`);
                    finish(false);
                    return;
                }

                try {
                    const [serial, rawMonitors, rawLogicalMonitors, layoutProps] = unpacked;
                    const ramGiB = readDeviceRamGiB();

                    const monitorMap = new Map();
                    for (const rm of rawMonitors) {
                        const [[connector, vendor, product, monSerial], rawModes, monProps] = rm;
                        monitorMap.set(String(connector), {
                            connector: String(connector),
                            vendor: String(vendor),
                            product: String(product),
                            serial: String(monSerial),
                            modes: rawModes.map(parseMode),
                            props: monProps,
                        });
                    }

                    const layoutModeRaw = layoutProps?.['layout-mode'];
                    const layoutModeVal = layoutModeRaw !== undefined
                        ? (typeof layoutModeRaw.unpack === 'function' ? Number(layoutModeRaw.unpack()) : Number(layoutModeRaw))
                        : 1;
                    const isPhysicalLayout = layoutModeVal === 2;
                    const isMultiMonitor = rawLogicalMonitors.length > 1;

                    let needsApply = false;
                    const newLogical = [];
                    let nextX = 0;

                    for (const lm of rawLogicalMonitors) {
                        const [origX, origY, curScale, transform, isPrimary, memberSpecs] = lm;
                        const tf = Number(transform) || 0;
                        const rotated90 = (tf % 2) === 1;
                        let targetScale = Number(curScale) || 1.0;
                        let modeSpanW = 0;
                        const monConfigs = [];

                        // Never independently mutate mirrored monitors (memberSpecs.length > 1)
                        // or scramble custom multi-monitor arrangements; preserve them verbatim.
                        const preserveVerbatim = memberSpecs.length > 1 || isMultiMonitor;

                        for (const spec of memberSpecs) {
                            const connector = String(spec[0]);
                            const info = monitorMap.get(connector);
                            if (!info) continue;

                            const currentMode = info.modes.find(m => m.isCurrent) ?? info.modes[0];
                            const pick = preserveVerbatim
                                ? (currentMode ? {mode: currentMode, scale: targetScale, currentMode, virtual: false} : null)
                                : pickBestModeAndScale(info, targetScale, ramGiB);
                            if (!pick) continue;

                            targetScale = pick.scale;
                            const rawW = rotated90 ? pick.mode.height : pick.mode.width;
                            const spanW = isPhysicalLayout ? rawW : Math.round(rawW / targetScale);
                            modeSpanW = Math.max(modeSpanW, spanW);

                            const modeChanged = pick.mode.id !== pick.currentMode.id;
                            const scaleChanged = Math.abs(targetScale - Number(curScale)) >= 0.02;
                            if (modeChanged || scaleChanged) {
                                needsApply = true;
                                console.warn(
                                    `[JonathanDesktop] Optimizing display ${connector} (${pick.virtual ? 'virtual' : 'physical'}): ` +
                                    `${pick.currentMode.width}x${pick.currentMode.height}@${curScale}x -> ` +
                                    `${pick.mode.width}x${pick.mode.height} (${pick.mode.id}) @${targetScale}x`
                                );
                            }

                            const monEntryProps = {};
                            const uscan = info.props?.['is-underscanning'];
                            if (uscan !== undefined) {
                                const uv = typeof uscan.unpack === 'function' ? Boolean(uscan.unpack()) : Boolean(uscan);
                                monEntryProps['enable_underscanning'] = new GLib.Variant('b', uv);
                            }
                            monConfigs.push([connector, pick.mode.id, monEntryProps]);
                        }

                        if (!monConfigs.length) continue;
                        newLogical.push([
                            preserveVerbatim ? (Number(origX) || 0) : nextX,
                            Number(origY) || 0,
                            targetScale,
                            tf,
                            Boolean(isPrimary),
                            monConfigs,
                        ]);
                        nextX += modeSpanW || 1920;
                    }

                    if (!needsApply || !newLogical.length) {
                        finish(false);
                        return;
                    }

                    const applyProps = {};
                    const layoutMode = layoutProps?.['layout-mode'];
                    if (layoutMode !== undefined) {
                        const lv = typeof layoutMode.unpack === 'function' ? Number(layoutMode.unpack()) : Number(layoutMode);
                        if (lv > 0) applyProps['layout-mode'] = new GLib.Variant('u', lv);
                    }

                    const buildParams = method => new GLib.Variant(
                        '(uua(iiduba(ssa{sv}))a{sv})',
                        [Number(serial), method, newLogical, applyProps]
                    );

                    // Step 1: Ask Mutter to VERIFY (method = 0) hardware/compositor safety first
                    conn.call(
                        BUS_NAME, OBJ_PATH, IFACE_NAME,
                        'ApplyMonitorsConfig',
                        buildParams(0),
                        null, Gio.DBusCallFlags.NONE, 4000, null,
                        (c2, r2) => {
                            try {
                                c2.call_finish(r2);
                            } catch (ve) {
                                console.warn(`[JonathanDesktop] DisplayConfig verify rejected proposed mode: ${ve.message}`);
                                finish(false);
                                return;
                            }
                            // Step 2: Apply safely for session (method = 1, non-prompting)
                            c2.call(
                                BUS_NAME, OBJ_PATH, IFACE_NAME,
                                'ApplyMonitorsConfig',
                                buildParams(1),
                                null, Gio.DBusCallFlags.NONE, 4000, null,
                                (c3, r3) => {
                                    try {
                                        c3.call_finish(r3);
                                        console.warn('[JonathanDesktop] Display resolution optimized successfully.');
                                        finish(true);
                                    } catch (ae) {
                                        console.warn(`[JonathanDesktop] DisplayConfig apply failed: ${ae.message}`);
                                        finish(false);
                                    }
                                }
                            );
                        }
                    );
                } catch (err) {
                    console.warn(`[JonathanDesktop] DisplayConfig error: ${err.message}`);
                    finish(false);
                }
            }
        );
    } catch (outerErr) {
        console.warn(`[JonathanDesktop] DisplayConfig unavailable: ${outerErr.message}`);
        finish(false);
    }
}
