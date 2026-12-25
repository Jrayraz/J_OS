// J_OS theme helpers and PIN hashing.

import GLib from 'gi://GLib';

const PIN_SALT = 'j-os-lock-v1:';

export function hashPin(pin) {
    const clean = String(pin ?? '').trim();
    if (!clean) return '';
    const cs = GLib.Checksum.new(GLib.ChecksumType.SHA256);
    cs.update(new TextEncoder().encode(`${PIN_SALT}${clean}`));
    return `sha256:${cs.get_string()}`;
}

export function verifyPin(pin, storedHash) {
    if (!storedHash) return false;
    return hashPin(pin) === storedHash;
}

/** Parse '#rrggbb', '#rgb', 'rgb(r,g,b)', or 'rgba(r,g,b,a)' into 0..1 floats. */
export function parseColor(str, fallback = {r: 0.333, g: 0.902, b: 1.0, a: 1.0}) {
    const s = String(str ?? '').trim();
    let m = s.match(/^#([0-9a-f]{6})([0-9a-f]{2})?$/i);
    if (m) {
        const n = parseInt(m[1], 16);
        const a = m[2] ? parseInt(m[2], 16) / 255 : 1.0;
        return {r: ((n >> 16) & 255) / 255, g: ((n >> 8) & 255) / 255, b: (n & 255) / 255, a};
    }
    m = s.match(/^#([0-9a-f]{3})$/i);
    if (m) {
        const h = m[1];
        return {
            r: parseInt(h[0] + h[0], 16) / 255,
            g: parseInt(h[1] + h[1], 16) / 255,
            b: parseInt(h[2] + h[2], 16) / 255,
            a: 1.0,
        };
    }
    m = s.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)$/i);
    if (m) {
        const r = Number(m[1]);
        const g = Number(m[2]);
        const b = Number(m[3]);
        const a = m[4] !== undefined ? Number(m[4]) : 1.0;
        if (!Number.isFinite(r) || !Number.isFinite(g) || !Number.isFinite(b) || !Number.isFinite(a))
            return fallback;
        return {
            r: Math.max(0, Math.min(255, r)) / 255,
            g: Math.max(0, Math.min(255, g)) / 255,
            b: Math.max(0, Math.min(255, b)) / 255,
            a: Math.max(0, Math.min(1, a)),
        };
    }
    return fallback;
}

export function rgbaString(c, alphaOverride = null) {
    const r = Math.round((Number.isFinite(c?.r) ? c.r : 0.333) * 255);
    const g = Math.round((Number.isFinite(c?.g) ? c.g : 0.902) * 255);
    const b = Math.round((Number.isFinite(c?.b) ? c.b : 1.0) * 255);
    const aRaw = alphaOverride !== null ? alphaOverride : (Number.isFinite(c?.a) ? c.a : 1.0);
    const aNum = Number(aRaw);
    const a = Math.max(0, Math.min(1, Number.isFinite(aNum) ? aNum : 1.0));
    return `rgba(${r}, ${g}, ${b}, ${a.toFixed(2)})`;
}

export function readTheme(settings) {
    const vitalsBg = settings.get_string('theme-vitals-bg') || 'rgba(3, 10, 16, 0.96)';
    const widgetBg = settings.get_string('theme-widget-bg') || 'rgba(5, 15, 23, 0.90)';
    const webappColor = settings.get_string('theme-webapp-color') || '#55e6ff';
    const textColor = settings.get_string('theme-text-color') || '#e7fbff';
    const accentColor = settings.get_string('theme-accent-color') || '#55e6ff';

    const accentRgb = parseColor(accentColor);
    const webappRgb = parseColor(webappColor);
    const textRgb = parseColor(textColor);

    return {
        vitalsBg,
        widgetBg,
        webappColor,
        textColor,
        accentColor,
        accentRgb: [accentRgb.r, accentRgb.g, accentRgb.b],
        accentBorder: rgbaString(accentRgb, 0.36),
        accentMuted: rgbaString(accentRgb, 0.68),
        widgetGlowBorder: rgbaString(accentRgb, 0.72),
        widgetGlow: rgbaString(accentRgb, 0.28),
        webappBorder: rgbaString(webappRgb, 0.72),
        webappGlow: rgbaString(webappRgb, 0.22),
        textMuted: rgbaString(textRgb, 0.62),
    };
}
