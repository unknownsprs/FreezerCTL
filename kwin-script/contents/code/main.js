// SPDX-License-Identifier: GPL-3.0-or-later
/*
 * FreezerCTL - KWin 6 Script (Plasma 6 / Wayland)
 *
 * Uses strictly Plasma 6 KWin scripting APIs (workspace.windowActivated,
 * workspace.windowAdded, workspace.windowRemoved, workspace.windowList,
 * workspace.currentDesktop, workspace.currentDesktopChanged,
 * window.pid, window.resourceClass, window.fullScreen, window.frameGeometry,
 * window.noBorder, window.output, window.unresponsive, window.minimized,
 * window.onAllDesktops, window.desktops).
 *
 * Notifies org.local.FreezerCTL on the session D-Bus when active window focus,
 * fullscreen / borderless-fullscreen state, unresponsive state, visible
 * side-by-side windows, or KWin script extra allowlist changes.
 */

const DBUS_SERVICE = "org.local.FreezerCTL";
const DBUS_PATH = "/FreezerCTL";
const DBUS_IFACE = "org.local.FreezerCTL";

// Tolerance in logical pixels for fractional scaling on Wayland.
const BORDERLESS_TOLERANCE_PX = 2;
const GEOMETRY_THROTTLE_MS = 150;

const connectedWindows = new Map();

let lastFocusState = {
    pid: -1,
    resourceClass: "",
    isFullscreen: false
};

let lastVisiblePidsKey = "";
let lastMonitorStateKey = "";
let lastTrackableActiveOut = null;
let geomDebounceTimer = null;
let geomPendingWin = null;
let geomActiveDirty = false;
let lastDaemonInstanceId = "";
let daemonSyncTimer = null;
const DAEMON_SYNC_DISCONNECTED_MS = 5000;
const DAEMON_SYNC_CONNECTED_MS = 15000;

function safeString(value) {
    if (value === null || value === undefined) {
        return "";
    }
    return String(value).trim();
}

function sendExtraAllowlist() {
    let rawCsv = "";
    try {
        rawCsv = safeString(readConfig("ExtraAllowlist", ""));
    } catch (_err) {
        return;
    }
    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "SetExtraAllowlist",
        rawCsv
    );
}

function isTrackableWindow(win) {
    if (!win) {
        return false;
    }
    if (
        win.deleted ||
        win.desktopWindow ||
        win.dock ||
        win.popupWindow ||
        win.specialWindow ||
        win.notification ||
        win.criticalNotification ||
        win.onScreenDisplay ||
        win.tooltip ||
        win.appletPopup ||
        win.splash
    ) {
        return false;
    }
    return true;
}

function getScreenGeometry(win) {
    if (win.output && win.output.geometry) {
        return win.output.geometry;
    }
    try {
        return workspace.clientArea(KWin.FullScreenArea, win);
    } catch (_err) {
        return null;
    }
}

function isBorderlessScreenSized(win) {
    if (!win || !win.noBorder || win.skipTaskbar) {
        return false;
    }
    if (win.maximizeMode && win.maximizeMode !== 0) {
        return false;
    }
    const fg = win.frameGeometry;
    const screen = getScreenGeometry(win);
    if (!fg || !screen || screen.width <= 0 || screen.height <= 0) {
        return false;
    }
    return (
        Math.abs(fg.x - screen.x) <= BORDERLESS_TOLERANCE_PX &&
        Math.abs(fg.y - screen.y) <= BORDERLESS_TOLERANCE_PX &&
        Math.abs(fg.width - screen.width) <= BORDERLESS_TOLERANCE_PX &&
        Math.abs(fg.height - screen.height) <= BORDERLESS_TOLERANCE_PX
    );
}

function isWindowFullscreen(win) {
    if (!isTrackableWindow(win)) {
        return false;
    }
    if (win.fullScreen) {
        return true;
    }
    return isBorderlessScreenSized(win);
}

function isOnCurrentDesktop(win) {
    if (win.onAllDesktops) {
        return true;
    }
    try {
        const cur = workspace.currentDesktop;
        if (!cur) {
            return true;
        }
        const desktops = win.desktops;
        if (desktops && desktops.length > 0) {
            for (let i = 0; i < desktops.length; i++) {
                if (desktops[i] === cur || (desktops[i] && cur && desktops[i].id === cur.id)) {
                    return true;
                }
            }
            return false;
        }
    } catch (_err) {
        return true;
    }
    return true;
}

function isOnCurrentActivity(win) {
    try {
        const curAct = workspace.currentActivity;
        const acts = win.activities;
        if (!curAct || !acts || acts.length === 0) {
            return true;
        }
        for (let i = 0; i < acts.length; i++) {
            if (acts[i] === curAct) {
                return true;
            }
        }
        return false;
    } catch (_err) {
        return true;
    }
}

function outputKey(win) {
    if (!win || !win.output) {
        return "default";
    }
    if (win.output.name) {
        return String(win.output.name);
    }
    const g = win.output.geometry;
    if (g) {
        return String(g.x) + "," + String(g.y) + "," + String(g.width) + "x" + String(g.height);
    }
    return "default";
}

function isWindowMaximizedOrFull(win) {
    if (!isTrackableWindow(win)) {
        return false;
    }
    if (isWindowFullscreen(win)) {
        return true;
    }
    const fg = win.frameGeometry;
    if (!fg || fg.width <= 0 || fg.height <= 0) {
        return false;
    }
    let area = null;
    try {
        area = workspace.clientArea(KWin.MaximizeArea, win);
    } catch (_err) {
        area = getScreenGeometry(win);
    }
    if (!area || area.width <= 0 || area.height <= 0) {
        area = getScreenGeometry(win);
    }
    if (!area || area.width <= 0 || area.height <= 0) {
        return false;
    }
    // Consider maximized / screen-filling if it covers >= 94% of the monitor work area in both axes.
    return fg.width >= area.width * 0.94 && fg.height >= area.height * 0.94;
}

function subtractRect(base, cut) {
    const bx1 = base.x;
    const by1 = base.y;
    const bx2 = base.x + base.width;
    const by2 = base.y + base.height;

    const cx1 = cut.x - BORDERLESS_TOLERANCE_PX;
    const cy1 = cut.y - BORDERLESS_TOLERANCE_PX;
    const cx2 = cut.x + cut.width + BORDERLESS_TOLERANCE_PX;
    const cy2 = cut.y + cut.height + BORDERLESS_TOLERANCE_PX;

    const ix1 = Math.max(bx1, cx1);
    const iy1 = Math.max(by1, cy1);
    const ix2 = Math.min(bx2, cx2);
    const iy2 = Math.min(by2, cy2);

    if (ix1 >= ix2 || iy1 >= iy2) {
        return [base];
    }

    const out = [];
    // Top strip
    if (iy1 - by1 > BORDERLESS_TOLERANCE_PX) {
        out.push({ x: bx1, y: by1, width: bx2 - bx1, height: iy1 - by1 });
    }
    // Bottom strip
    if (by2 - iy2 > BORDERLESS_TOLERANCE_PX) {
        out.push({ x: bx1, y: iy2, width: bx2 - bx1, height: by2 - iy2 });
    }
    // Left middle strip
    if (ix1 - bx1 > BORDERLESS_TOLERANCE_PX) {
        out.push({ x: bx1, y: iy1, width: ix1 - bx1, height: iy2 - iy1 });
    }
    // Right middle strip
    if (bx2 - ix2 > BORDERLESS_TOLERANCE_PX) {
        out.push({ x: ix2, y: iy1, width: bx2 - ix2, height: iy2 - iy1 });
    }
    return out;
}

function isRectOccludedBy(rect, coverRects) {
    if (!rect || rect.width <= 0 || rect.height <= 0) {
        return false;
    }
    let remaining = [{ x: rect.x, y: rect.y, width: rect.width, height: rect.height }];
    for (let i = 0; i < coverRects.length; i++) {
        const cut = coverRects[i];
        const next = [];
        for (let j = 0; j < remaining.length; j++) {
            const pieces = subtractRect(remaining[j], cut);
            for (let k = 0; k < pieces.length; k++) {
                next.push(pieces[k]);
            }
        }
        remaining = next;
        if (remaining.length === 0) {
            return true;
        }
        if (remaining.length > 64) {
            return false;
        }
    }
    return remaining.length === 0;
}

function isCandidateVisibleOnDesktop(win) {
    if (!isTrackableWindow(win)) {
        return false;
    }
    if (win.minimized || win.hidden) {
        return false;
    }
    if (!isOnCurrentDesktop(win) || !isOnCurrentActivity(win)) {
        return false;
    }
    return true;
}

function sortWindowItems(itemsMap) {
    return Array.from(itemsMap.values()).sort((a, b) => {
        if (a.pid !== b.pid) {
            return a.pid - b.pid;
        }
        return a.class < b.class ? -1 : (a.class > b.class ? 1 : 0);
    });
}

function sendVisibleWindows(force, excludedWin) {
    const activeWin = workspace.activeWindow;
    if (activeWin && activeWin !== excludedWin && isTrackableWindow(activeWin)) {
        lastTrackableActiveOut = outputKey(activeWin);
    }
    const activeOut = lastTrackableActiveOut;

    let ordered = [];
    try {
        ordered = workspace.stackingOrder && workspace.stackingOrder.length > 0
            ? workspace.stackingOrder
            : workspace.windowList();
    } catch (_err) {
        try {
            ordered = workspace.windowList();
        } catch (_err2) {
            return;
        }
    }

    // Group candidate windows per monitor preserving bottom-to-top Z-order.
    const byOutput = new Map();
    for (let i = 0; i < ordered.length; i++) {
        const w = ordered[i];
        if (excludedWin && w === excludedWin) {
            continue;
        }
        if (!isCandidateVisibleOnDesktop(w)) {
            continue;
        }
        const ok = outputKey(w);
        if (!byOutput.has(ok)) {
            byOutput.set(ok, []);
        }
        byOutput.get(ok).push(w);
    }

    const visibleItemsMap = new Map();
    const otherMonitorFullMap = new Map();
    const visibleFullscreenClassSet = new Set();

    for (const [outKey, winList] of byOutput.entries()) {
        const coverRects = [];
        let coveredByFullscreen = false;

        // Walk top-to-bottom on this monitor so higher windows occlude lower ones.
        for (let i = winList.length - 1; i >= 0; i--) {
            const w = winList[i];
            const fg = w.frameGeometry;
            const occluded = coveredByFullscreen || isRectOccludedBy(fg, coverRects);

            const isFs = isWindowFullscreen(w);
            if (!occluded) {
                const pid = typeof w.pid === "number" && w.pid > 0 ? Math.trunc(w.pid) : 0;
                const cls = safeString(w.resourceClass);
                if (pid > 0 || cls.length > 0) {
                    const entryKey = String(pid) + ":" + cls;
                    visibleItemsMap.set(entryKey, { pid: pid, class: cls });
                    // Protect a fullscreen/maximized top window on a DIFFERENT monitor from activeWin.
                    if (activeOut !== null && outKey !== activeOut && (isFs || isWindowMaximizedOrFull(w))) {
                        otherMonitorFullMap.set(entryKey, { pid: pid, class: cls });
                    }
                }
                if (isFs && cls.length > 0) {
                    visibleFullscreenClassSet.add(cls);
                }
            }

            if (isFs) {
                coveredByFullscreen = true;
            }
            if (fg && fg.width > 0 && fg.height > 0) {
                coverRects.push(fg);
            }
        }
    }

    const forceSend = force === true;
    const sortedVisibleItems = sortWindowItems(visibleItemsMap);
    const visPayload = JSON.stringify(sortedVisibleItems);
    if (forceSend || visPayload !== lastVisiblePidsKey) {
        lastVisiblePidsKey = visPayload;
        // KWin 6 callDBus marshals JS arrays as D-Bus "av"; pass JSON strings instead.
        callDBus(
            DBUS_SERVICE,
            DBUS_PATH,
            DBUS_IFACE,
            "OnVisibleWindowsChanged",
            visPayload
        );
    }

    const sortedOtherMonItems = sortWindowItems(otherMonitorFullMap);
    const sortedFsClasses = Array.from(visibleFullscreenClassSet).sort();
    const otherPayload = JSON.stringify(sortedOtherMonItems);
    const fsPayload = JSON.stringify(sortedFsClasses);
    const monKey = otherPayload + "|" + fsPayload;
    if (forceSend || monKey !== lastMonitorStateKey) {
        lastMonitorStateKey = monKey;
        callDBus(
            DBUS_SERVICE,
            DBUS_PATH,
            DBUS_IFACE,
            "OnMonitorStateChanged",
            otherPayload,
            fsPayload
        );
    }
}

function sendFocusChanged(pid, resourceClass, isFullscreen) {
    const normalizedPid = typeof pid === "number" && pid > 0 ? Math.trunc(pid) : 0;
    const normalizedClass = safeString(resourceClass);
    const normalizedFs = Boolean(isFullscreen);

    if (
        lastFocusState.pid === normalizedPid &&
        lastFocusState.resourceClass === normalizedClass &&
        lastFocusState.isFullscreen === normalizedFs
    ) {
        return;
    }

    lastFocusState = {
        pid: normalizedPid,
        resourceClass: normalizedClass,
        isFullscreen: normalizedFs
    };

    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "OnFocusChanged",
        normalizedPid,
        normalizedClass,
        normalizedFs
    );
}

function sendWindowTracked(win) {
    if (!isTrackableWindow(win)) {
        return;
    }
    const pid = typeof win.pid === "number" && win.pid > 0 ? Math.trunc(win.pid) : 0;
    const resourceClass = safeString(win.resourceClass);
    const key = windowKey(win);
    if (resourceClass.length === 0 || (pid <= 0 && key.length === 0)) {
        return;
    }
    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "OnWindowTracked",
        pid,
        resourceClass,
        key
    );
}

function sendWindowClosed(pid, key) {
    const normalizedPid = typeof pid === "number" && pid > 0 ? Math.trunc(pid) : 0;
    const normalizedKey = safeString(key);
    if (normalizedPid <= 0 && normalizedKey.length === 0) {
        return;
    }
    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "OnWindowClosed",
        normalizedPid,
        normalizedKey
    );
}

function sendWindowUnresponsive(win) {
    if (!win) {
        return;
    }
    const pid = typeof win.pid === "number" && win.pid > 0 ? Math.trunc(win.pid) : 0;
    const resourceClass = safeString(win.resourceClass);
    if (pid <= 0 && resourceClass.length === 0) {
        return;
    }
    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "OnWindowUnresponsive",
        pid,
        resourceClass
    );
}

function sendWindowWake(win, reason) {
    if (!win) {
        return;
    }
    const pid = typeof win.pid === "number" && win.pid > 0 ? Math.trunc(win.pid) : 0;
    const resourceClass = safeString(win.resourceClass);
    if (pid <= 0 && resourceClass.length === 0) {
        return;
    }
    callDBus(
        DBUS_SERVICE,
        DBUS_PATH,
        DBUS_IFACE,
        "OnWindowWake",
        pid,
        safeString(reason) || "unminimized",
        resourceClass
    );
}

function notifyForActiveWindow(win, excludedWin) {
    if (!win || !isTrackableWindow(win)) {
        sendVisibleWindows(false, excludedWin);
        sendFocusChanged(0, "", false);
        return;
    }
    const pid = typeof win.pid === "number" && win.pid > 0 ? Math.trunc(win.pid) : 0;
    const resourceClass = safeString(win.resourceClass);
    const isFs = isWindowFullscreen(win);
    sendWindowTracked(win);
    sendVisibleWindows(false, excludedWin);
    sendFocusChanged(pid, resourceClass, isFs);
}

function windowKey(win) {
    if (win.internalId !== undefined && win.internalId !== null) {
        return String(win.internalId);
    }
    return String(win.pid) + ":" + safeString(win.resourceClass);
}

function registerWindow(win, skipNotify) {
    if (!isTrackableWindow(win)) {
        return;
    }
    const key = windowKey(win);
    const pid = typeof win.pid === "number" && win.pid > 0 ? Math.trunc(win.pid) : 0;
    const cls = safeString(win.resourceClass);
    if (connectedWindows.has(key)) {
        const existing = connectedWindows.get(key);
        if (existing && (existing.pid <= 0 || !existing.resourceClass) && pid > 0 && cls) {
            connectedWindows.set(key, { pid: pid, resourceClass: cls });
            if (!skipNotify) {
                sendWindowTracked(win);
            }
        }
        return;
    }

    connectedWindows.set(key, { pid: pid, resourceClass: cls });
    if (!skipNotify) {
        sendWindowTracked(win);
    }

    const onStateChanged = () => {
        if (workspace.activeWindow === win) {
            notifyForActiveWindow(win);
        } else {
            sendVisibleWindows(false);
        }
    };

    if (win.fullScreenChanged) {
        win.fullScreenChanged.connect(onStateChanged);
    }
    if (win.frameGeometryChanged) {
        win.frameGeometryChanged.connect(() => {
            if (win.move || win.resize) {
                return;
            }
            if (typeof QTimer === "undefined") {
                onStateChanged();
                return;
            }
            geomPendingWin = win;
            if (workspace.activeWindow === win) {
                geomActiveDirty = true;
            }
            if (!geomDebounceTimer) {
                geomDebounceTimer = new QTimer();
                geomDebounceTimer.singleShot = true;
                geomDebounceTimer.timeout.connect(() => {
                    const pending = geomPendingWin;
                    const activeDirty = geomActiveDirty;
                    geomPendingWin = null;
                    geomActiveDirty = false;
                    const active = workspace.activeWindow;
                    if ((activeDirty || (pending && active === pending)) && active && isTrackableWindow(active)) {
                        notifyForActiveWindow(active);
                    } else {
                        sendVisibleWindows(false);
                    }
                });
            }
            geomDebounceTimer.start(GEOMETRY_THROTTLE_MS);
        });
    }
    if (win.interactiveMoveResizeFinished) {
        win.interactiveMoveResizeFinished.connect(onStateChanged);
    }
    if (win.maximizedChanged) {
        win.maximizedChanged.connect(onStateChanged);
    }
    if (win.decorationChanged) {
        win.decorationChanged.connect(onStateChanged);
    }
    if (win.decorationPolicyChanged) {
        win.decorationPolicyChanged.connect(onStateChanged);
    }
    if (win.minimizedChanged) {
        win.minimizedChanged.connect(() => {
            if (!win.minimized) {
                sendWindowWake(win, "unminimized");
            }
            sendVisibleWindows(false);
        });
    }
    if (win.hiddenChanged) {
        win.hiddenChanged.connect(() => sendVisibleWindows(false));
    }
    if (win.demandsAttentionChanged) {
        win.demandsAttentionChanged.connect(() => {
            if (win.demandsAttention) {
                sendWindowWake(win, "demands_attention");
            }
        });
    }
    if (win.desktopsChanged) {
        win.desktopsChanged.connect(() => sendVisibleWindows(false));
    }
    if (win.activitiesChanged) {
        win.activitiesChanged.connect(() => sendVisibleWindows(false));
    }
    if (win.outputChanged) {
        win.outputChanged.connect(() => sendVisibleWindows(false));
    }
    if (win.unresponsiveChanged) {
        win.unresponsiveChanged.connect(() => {
            if (win.unresponsive) {
                sendWindowUnresponsive(win);
            }
        });
    }
}

function unregisterWindow(win) {
    if (!win) {
        return;
    }
    if (geomPendingWin === win) {
        geomPendingWin = null;
    }
    const key = windowKey(win);
    const entry = connectedWindows.get(key);
    connectedWindows.delete(key);

    if (entry) {
        sendWindowClosed(entry.pid, key);
    }

    if (!workspace.activeWindow || workspace.activeWindow === win) {
        notifyForActiveWindow(workspace.activeWindow === win ? null : workspace.activeWindow, win);
    } else {
        sendVisibleWindows(false, win);
    }
}

workspace.windowAdded.connect((win) => {
    registerWindow(win);
    sendVisibleWindows(false);
});
workspace.windowRemoved.connect(unregisterWindow);
workspace.windowActivated.connect((win) => {
    if (win) {
        registerWindow(win);
    }
    notifyForActiveWindow(win);
});
if (workspace.currentDesktopChanged) {
    workspace.currentDesktopChanged.connect(() => sendVisibleWindows(false));
}
if (workspace.currentActivityChanged) {
    workspace.currentActivityChanged.connect(() => sendVisibleWindows(false));
}
let stackingDebounceTimer = null;
const STACKING_THROTTLE_MS = 50;
if (workspace.stackingOrderChanged) {
    workspace.stackingOrderChanged.connect(() => {
        if (typeof QTimer === "undefined") {
            sendVisibleWindows(false);
            return;
        }
        if (!stackingDebounceTimer) {
            stackingDebounceTimer = new QTimer();
            stackingDebounceTimer.singleShot = true;
            stackingDebounceTimer.timeout.connect(() => sendVisibleWindows(false));
        }
        stackingDebounceTimer.start(STACKING_THROTTLE_MS);
    });
}

if (typeof options !== "undefined" && options.configChanged) {
    options.configChanged.connect(sendExtraAllowlist);
}

function resetDedupState() {
    lastFocusState = {
        pid: -1,
        resourceClass: "",
        isFullscreen: false
    };
    lastVisiblePidsKey = "";
    lastMonitorStateKey = "";
}

function resyncAllToDaemon() {
    resetDedupState();
    sendExtraAllowlist();
    const list = workspace.windowList();
    for (let i = 0; i < list.length; i++) {
        registerWindow(list[i], true);
        sendWindowTracked(list[i]);
    }
    sendVisibleWindows(true);
    notifyForActiveWindow(workspace.activeWindow);
}

function scheduleDaemonSync(intervalMs) {
    if (typeof QTimer === "undefined") {
        return;
    }
    if (!daemonSyncTimer) {
        daemonSyncTimer = new QTimer();
        daemonSyncTimer.singleShot = false;
        daemonSyncTimer.timeout.connect(function () {
            checkDaemonSync(true);
        });
    }
    daemonSyncTimer.interval = intervalMs;
    if (!daemonSyncTimer.active) {
        daemonSyncTimer.start(intervalMs);
    }
}

function checkDaemonSync(resyncOnFirstConnect) {
    try {
        callDBus(
            DBUS_SERVICE,
            DBUS_PATH,
            DBUS_IFACE,
            "Ping",
            function (instanceId) {
                const id = safeString(instanceId);
                if (!id) {
                    scheduleDaemonSync(DAEMON_SYNC_DISCONNECTED_MS);
                    return;
                }
                if (id !== lastDaemonInstanceId) {
                    const shouldResync =
                        lastDaemonInstanceId.length > 0 || Boolean(resyncOnFirstConnect);
                    lastDaemonInstanceId = id;
                    if (shouldResync) {
                        resyncAllToDaemon();
                    }
                }
                scheduleDaemonSync(DAEMON_SYNC_CONNECTED_MS);
            }
        );
    } catch (_err) {
        scheduleDaemonSync(DAEMON_SYNC_DISCONNECTED_MS);
    }
}

// Register already-open windows locally and let the first successful Ping
// perform a full resync so startup never drops or duplicates initial D-Bus calls.
const existingWindows = workspace.windowList();
for (let i = 0; i < existingWindows.length; i++) {
    registerWindow(existingWindows[i], true);
}
checkDaemonSync(true);
scheduleDaemonSync(DAEMON_SYNC_DISCONNECTED_MS);
