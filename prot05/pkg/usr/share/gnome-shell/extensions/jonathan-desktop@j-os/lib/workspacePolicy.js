// Configurable workspace policy for J_OS Desktop (prot03).
//
// Keeps policy (workspace numbers, Chrome identity, feature toggles, and
// protected UI rules) completely decoupled from window/widget implementation.
//
// Two independent selection axes:
//   Axis 1: J_OS desktop layout ('base' | 'pulse')
//   Axis 2: Ubuntu GNOME workspace index (0..3 -> Workspaces 1..4)
//
// Pulse and BASE Workspaces 1 & 2 are strictly invariant here. Only BASE's
// Workspace 3 (chrome-workspace) and Workspace 4 (ubuntu-classic-workspace)
// fallback routes are governed by these optional toggles (all default false).

export const DEFAULT_POLICY = Object.freeze({
    chromeWorkspaceEnabled: false,
    ubuntuClassicWorkspaceEnabled: false,
    workspaceUiVisibilityEnabled: false,
    chromeDockFocusEnabled: false,
    chromeWorkspaceIndex: 2,         // 0-based -> Ubuntu Workspace 3
    ubuntuClassicWorkspaceIndex: 3,  // 0-based -> Ubuntu Workspace 4
    chromeDesktopId: 'microsoft-edge.desktop',
    chromeBinary: '/usr/bin/microsoft-edge-stable',
    ws3BrowserStartupUrl: 'https://suno.com/@jomarham3577',
    ws3BrowserOpenCopilot: true,
    chromeAutoRecoverCrash: true,
});

function safeBool(settings, key, fallback) {
    try { return settings ? Boolean(settings.get_boolean(key)) : fallback; } catch (_) { return fallback; }
}

function safeInt(settings, key, fallback, min = 0, max = 3) {
    try {
        const v = settings ? Number(settings.get_int(key)) : fallback;
        return Number.isInteger(v) && v >= min && v <= max ? v : fallback;
    } catch (_) {
        return fallback;
    }
}

function safeStr(settings, key, fallback) {
    try {
        const v = settings ? String(settings.get_string(key) ?? '').trim() : '';
        return v || fallback;
    } catch (_) {
        return fallback;
    }
}

function safeStrAllowEmpty(settings, key, fallback) {
    try {
        if (!settings) return fallback;
        return String(settings.get_string(key) ?? '').trim();
    } catch (_) {
        return fallback;
    }
}

/**
 * Read the current prot03/prot04 workspace policy from GSettings.
 */
export function readWorkspacePolicy(settings) {
    const chromeDesktopId = safeStr(settings, 'chrome-desktop-id', DEFAULT_POLICY.chromeDesktopId);
    // BASE Workspaces 1 & 2 (indices 0 & 1) are strictly invariant; clamp prot03 slots to 2..3
    // and prevent WS3 Browser and Classic Ubuntu workspaces from colliding on the same index.
    const chromeIdx = safeInt(settings, 'chrome-workspace-index', DEFAULT_POLICY.chromeWorkspaceIndex, 2, 3);
    let classicIdx = safeInt(settings, 'ubuntu-classic-workspace-index', DEFAULT_POLICY.ubuntuClassicWorkspaceIndex, 2, 3);
    if (classicIdx === chromeIdx)
        classicIdx = chromeIdx === 2 ? 3 : 2;
    return {
        chromeWorkspaceEnabled: safeBool(settings, 'chrome-workspace-enabled', false),
        ubuntuClassicWorkspaceEnabled: safeBool(settings, 'ubuntu-classic-workspace-enabled', false),
        workspaceUiVisibilityEnabled: safeBool(settings, 'workspace-ui-visibility-enabled', false),
        chromeDockFocusEnabled: safeBool(settings, 'chrome-dock-focus-enabled', false),
        chromeWorkspaceIndex: chromeIdx,
        ubuntuClassicWorkspaceIndex: classicIdx,
        chromeDesktopId: chromeDesktopId.endsWith('.desktop') ? chromeDesktopId : `${chromeDesktopId}.desktop`,
        chromeBinary: safeStr(settings, 'chrome-binary', DEFAULT_POLICY.chromeBinary),
        ws3BrowserStartupUrl: safeStrAllowEmpty(settings, 'ws3-browser-startup-url', DEFAULT_POLICY.ws3BrowserStartupUrl),
        ws3BrowserOpenCopilot: safeBool(settings, 'ws3-browser-open-copilot', DEFAULT_POLICY.ws3BrowserOpenCopilot),
        chromeAutoRecoverCrash: safeBool(settings, 'chrome-auto-recover-crash', true),
    };
}

/**
 * Resolve the effective workspace mode for (activeDesktop, workspaceIndex).
 *
 * Returns one of:
 *   - 'pulse'        : Pulse J_OS layout on any Ubuntu workspace (always unchanged)
 *   - 'sec-home'     : J_OS-Sec WS1 (Jonathan-DAR) & WS2 (Security Vault) with BASE-symmetric cards
 *   - 'sec-classic'  : J_OS-Sec WS3 & WS4 clean classic Ubuntu desktop stubs
 *   - 'base-home'    : Standard BASE surface (WS1, WS2, or WS3/WS4 when toggles off)
 *   - 'base-chrome'  : BASE layout + dedicated WS3 System Browser
 *   - 'base-classic' : BASE layout + familiar Ubuntu/GNOME desktop workspace (WS4)
 */
export function resolveWorkspaceMode(activeDesktop, workspaceIndex, policy) {
    if (activeDesktop === 'pulse')
        return 'pulse';

    if (activeDesktop === 'sec')
        return (workspaceIndex === 0 || workspaceIndex === 1) ? 'sec-home' : 'sec-classic';

    // BASE Workspaces 1 (idx 0) and 2 (idx 1) are strictly preserved.
    if (workspaceIndex === 0 || workspaceIndex === 1)
        return 'base-home';

    if (policy?.chromeWorkspaceEnabled && workspaceIndex === policy.chromeWorkspaceIndex)
        return 'base-chrome';

    if (policy?.ubuntuClassicWorkspaceEnabled && workspaceIndex === policy.ubuntuClassicWorkspaceIndex)
        return 'base-classic';

    return 'base-home';
}

/**
 * Determine whether the four J_OS home cards (NOW PLAYING, NODE, CLIPBOARD, SCRATCH)
 * should be instantiated on the current (activeDesktop, workspaceIndex).
 *
 * - Pulse: ALWAYS true (unchanged).
 * - J_OS-Sec: true on WS1 & WS2 (matching BASE WS1/WS2 geometry & symmetry);
 *   false on WS3 & WS4 (clean classic Ubuntu desktop stubs).
 * - BASE WS1 / WS2: ALWAYS true (unchanged).
 * - BASE WS3 / WS4: false when workspace-ui-visibility-enabled is true AND the
 *   workspace is in 'base-chrome' or 'base-classic' mode.
 */
export function shouldInstantiateHomeCards(activeDesktop, workspaceIndex, policy) {
    if (activeDesktop === 'pulse')
        return true;
    if (activeDesktop === 'sec')
        return workspaceIndex === 0 || workspaceIndex === 1;
    if (workspaceIndex === 0 || workspaceIndex === 1)
        return true;
    if (!policy?.workspaceUiVisibilityEnabled)
        return true;

    const mode = resolveWorkspaceMode(activeDesktop, workspaceIndex, policy);
    if (mode === 'base-chrome' || mode === 'base-classic')
        return false;

    if (workspaceIndex === policy.chromeWorkspaceIndex || workspaceIndex === policy.ubuntuClassicWorkspaceIndex)
        return false;

    return true;
}

/**
 * Compute full usable bounds for BASE WS3 Chrome from layout.work.
 * GNOME Shell's monitor work area already excludes the Ubuntu top system bar,
 * the fixed right Ubuntu Dock, and the J_OS bottom vitals bar (strut).
 * The bottom-left Desktop Selection control floats above Chrome as shell chrome.
 */
export function computeChromeBounds(layout) {
    if (!layout?.work)
        return null;
    const {x, y, width, height} = layout.work;
    if (width < 200 || height < 200)
        return null;
    return {x, y, width, height};
}

/**
 * Returns true if any prot03 workspace feature is active.
 */
export function anyProt03FeatureEnabled(policy) {
    return Boolean(
        policy?.chromeWorkspaceEnabled ||
        policy?.ubuntuClassicWorkspaceEnabled ||
        policy?.workspaceUiVisibilityEnabled ||
        policy?.chromeDockFocusEnabled
    );
}
