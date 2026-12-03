/**
 * D-020 Web UI — Core application module.
 *
 * Handles SPA view switching, WebSocket lifecycle management, and
 * shared utilities. Each view module (dashboard.js, measure.js, etc.)
 * registers itself via PiAudio.registerView().
 */

"use strict";

var PiAudio = (function () {

    // -- Constants --

    var RECONNECT_BASE_MS = 500;
    var RECONNECT_MAX_MS = 10000;
    var STALE_CHECK_MS = 5000;      // F-134: staleness check interval
    var STALE_THRESHOLD_MS = 10000; // F-134: force-close after 10s silence
    // F-608 (AE r3 43091753, O1 + O3): /ws/system sends at least once a
    // second, so 3 s of silence is a fault. At that mark the socket counts
    // as lost for the display (the "Connection lost" overlay) and the gate
    // consumers get one synthetic gate "unknown"; the F-134 force-close
    // stays at 10 s. The first fresh frame restores both.
    var STALE_DISPLAY_MS = { "/ws/system": 3000 };
    var STALE_CHECK_PATH_MS = { "/ws/system": 1000 };
    var GATE_PATH = "/ws/system";

    var params = new URLSearchParams(window.location.search);
    var scenario = params.get("scenario") || "A";
    var freezeTime = params.get("freeze_time") || "";

    // -- State --

    var activeView = "dashboard";
    var views = {};          // { name: { init(), onShow(), onHide() } }
    var globalConsumers = {}; // { name: { init(), onMonitoring(), onSystem(), onMeasurement() } }
    var sockets = {};        // { path: { ws, connected, attempt, onMessage, onConn } }
    var initialized = false;
    var pcmChannels = 2;     // default; overwritten by /api/v1/status fetch at init

    // Map WebSocket paths to globalConsumer callback names
    var WS_PATH_TO_CALLBACK = {
        "/ws/monitoring": "onMonitoring",
        "/ws/system": "onSystem",
        "/ws/measurement": "onMeasurement"
    };

    // -- View management --

    function registerView(name, module) {
        views[name] = module;
    }

    function registerGlobalConsumer(name, consumer) {
        globalConsumers[name] = consumer;
        if (initialized && consumer.init) consumer.init();
    }

    function dispatchToGlobalConsumers(path, data) {
        var callbackName = WS_PATH_TO_CALLBACK[path];
        if (!callbackName) return;
        for (var key in globalConsumers) {
            var gc = globalConsumers[key];
            if (gc[callbackName]) {
                try {
                    gc[callbackName](data);
                } catch (e) {
                    // Don't let a failing consumer break others
                }
            }
        }
    }

    // F-608 O3: the gate displays (banner, MUTE, Config indicator) show
    // their existing UNKNOWN states. Only global consumers get it, never a
    // path's own handler; ``stale: true`` marks it as no reading.
    function dispatchGateUnknown() {
        dispatchToGlobalConsumers(GATE_PATH,
            { gate: { state: "unknown" }, stale: true });
    }

    function switchView(name) {
        if (name === activeView) return;
        var viewEls = document.querySelectorAll(".view");
        var tabEls = document.querySelectorAll(".nav-tab");

        for (var i = 0; i < viewEls.length; i++) {
            viewEls[i].classList.remove("active");
        }
        for (var j = 0; j < tabEls.length; j++) {
            tabEls[j].classList.remove("active");
        }

        var target = document.getElementById("view-" + name);
        if (target) target.classList.add("active");

        var tab = document.querySelector('.nav-tab[data-view="' + name + '"]');
        if (tab) tab.classList.add("active");

        if (views[activeView] && views[activeView].onHide) {
            views[activeView].onHide();
        }
        activeView = name;
        if (views[activeView] && views[activeView].onShow) {
            views[activeView].onShow();
        }
    }

    // -- WebSocket management --

    function connectWebSocket(path, onMessage, onConn) {
        var state = { ws: null, connected: false, stale: false, attempt: 0 };
        sockets[path] = state;
        var displayStaleMs = STALE_DISPLAY_MS[path] || 0;
        var checkMs = STALE_CHECK_PATH_MS[path] || STALE_CHECK_MS;

        // F-608: mark the socket lost for the display (once per loss).
        function markLost() {
            if (state.stale) return;
            state.stale = true;
            updateConnectionDot();
            if (path === GATE_PATH) dispatchGateUnknown();
        }

        function connect() {
            var proto = window.location.protocol === "https:" ? "wss:" : "ws:";
            var url = proto + "//" + window.location.host + path + "?scenario=" + scenario;
            if (freezeTime) url += "&freeze_time=" + freezeTime;
            var ws = new WebSocket(url);
            state.ws = ws;

            // F-134: staleness watchdog — force-close if no data for STALE_THRESHOLD_MS.
            var lastDataTime = Date.now();
            var stalenessTimer = setInterval(function () {
                if (ws.readyState !== WebSocket.OPEN) return;
                var silent = Date.now() - lastDataTime;
                if (displayStaleMs && silent >= displayStaleMs) markLost();
                if (silent > STALE_THRESHOLD_MS) {
                    console.warn("[F-134] WebSocket stale for " + path +
                        ", forcing reconnect");
                    ws.close();
                }
            }, checkMs);

            ws.onopen = function () {
                state.connected = true;
                state.attempt = 0;
                lastDataTime = Date.now();
                if (onConn) onConn(true);
                updateConnectionDot();
            };

            ws.onmessage = function (ev) {
                lastDataTime = Date.now();
                if (state.stale) {
                    // The fresh frame below restores the gate displays.
                    state.stale = false;
                    updateConnectionDot();
                }
                try {
                    var data = JSON.parse(ev.data);
                    onMessage(data);
                    dispatchToGlobalConsumers(path, data);
                } catch (e) {
                    // ignore parse errors
                }
            };

            ws.onclose = function () {
                clearInterval(stalenessTimer);
                state.connected = false;
                if (onConn) onConn(false);
                if (displayStaleMs) {
                    // Stays lost until the first frame after the reconnect.
                    if (path === GATE_PATH && !state.stale) dispatchGateUnknown();
                    state.stale = true;
                }
                updateConnectionDot();
                scheduleReconnect();
            };

            ws.onerror = function () {
                // onclose fires after this
            };
        }

        function scheduleReconnect() {
            var delay = Math.min(
                RECONNECT_BASE_MS * Math.pow(2, state.attempt),
                RECONNECT_MAX_MS
            );
            state.attempt++;
            setTimeout(connect, delay);
        }

        connect();
    }

    function updateConnectionDot() {
        var allConnected = true;
        for (var path in sockets) {
            if (!sockets[path].connected || sockets[path].stale) {
                allConnected = false;
                break;
            }
        }

        var dot = document.getElementById("conn-dot");
        if (dot) dot.classList.toggle("connected", allConnected);

        var overlay = document.getElementById("reconnect-overlay");
        if (overlay) overlay.classList.toggle("visible", !allConnected);
    }

    // -- Shared DOM helpers --

    // -- CSS variable cache (read once at init) --

    var _cssVarCache = {};
    function cssVar(name) {
        if (!_cssVarCache[name]) {
            _cssVarCache[name] = getComputedStyle(document.documentElement)
                .getPropertyValue(name).trim();
        }
        return _cssVarCache[name];
    }

    // UX anti-flicker: write the DOM only when the displayed text or its
    // colour class actually changes.
    function setText(id, text, colorClass) {
        var el = document.getElementById(id);
        if (!el) return;
        var key = text + "\u0000" + (colorClass || "");
        if (el._piLast === key) return;
        el._piLast = key;
        el.textContent = text;
        el.className = el.className.replace(/\bc-(safe|warning|danger|primary|accent|grey)\b/g, "").replace(/\bno-data\b/g, "").trim();
        if (colorClass) el.classList.add(colorClass);
    }

    function cpuColor(pct) {
        if (pct >= 80) return "c-danger";
        if (pct >= 60) return "c-warning";
        return "c-safe";
    }

    function cpuColorRaw(pct) {
        if (pct >= 80) return "var(--danger)";
        if (pct >= 60) return "var(--warning)";
        return "var(--safe)";
    }

    function tempColor(temp) {
        if (temp >= 80) return "c-danger";
        if (temp >= 75) return "c-warning";
        return "c-safe";
    }

    // UX: temperature colour with hysteresis, so a value hovering at a
    // threshold does not flicker. Amber from 75 C, back below 73 C; red
    // from 80 C, back below 78 C. `prev` is the previous level (0/1/2).
    function tempLevelHyst(temp, prev) {
        if (temp >= 80 || (prev === 2 && temp >= 78)) return 2;
        if (temp >= 75 || (prev >= 1 && temp >= 73)) return 1;
        return 0;
    }

    function tempColorRaw(temp) {
        if (temp >= 80) return "var(--danger)";
        if (temp >= 75) return "var(--warning)";
        return "var(--safe)";
    }

    function memColor(pct) {
        if (pct >= 85) return "c-danger";
        if (pct >= 70) return "c-warning";
        return "c-safe";
    }

    function memColorRaw(pct) {
        if (pct >= 85) return "var(--danger)";
        if (pct >= 70) return "var(--warning)";
        return "var(--safe)";
    }

    function dspLoadColor(pct) {
        if (pct >= 75) return "c-danger";
        if (pct >= 50) return "c-warning";
        return "c-safe";
    }

    function dspLoadColorRaw(pct) {
        if (pct >= 75) return "var(--danger)";
        if (pct >= 50) return "var(--warning)";
        return "var(--safe)";
    }

    function setGauge(id, pct, text, color) {
        var fill = document.getElementById(id + '-fill');
        var txt = document.getElementById(id + '-text');
        var key = Math.round(pct) + "|" + text + "|" + color;
        if (fill && fill._piLast === key) return;
        if (fill) fill._piLast = key;
        if (fill) {
            fill.style.width = Math.min(100, Math.max(0, pct)) + '%';
            fill.style.backgroundColor = color;
        }
        if (txt) {
            txt.textContent = text;
            txt.classList.remove('c-grey', 'no-data');
        }
    }

    function splColor(db) {
        if (db >= 100) return "c-danger";
        if (db >= 95) return "c-accent";
        if (db >= 85) return "c-warning";
        return "c-safe";
    }

    function splColorRaw(db) {
        if (db >= 100) return "var(--danger)";
        if (db >= 95) return "var(--accent)";
        if (db >= 85) return "var(--warning)";
        return "var(--safe)";
    }

    // -- Initialization --

    function initModules() {
        var tabs = document.querySelectorAll(".nav-tab");
        for (var i = 0; i < tabs.length; i++) {
            tabs[i].addEventListener("click", function () {
                switchView(this.dataset.view);
            });
        }

        for (var name in views) {
            if (views[name].init) views[name].init();
        }

        for (var gcName in globalConsumers) {
            if (globalConsumers[gcName].init) globalConsumers[gcName].init();
        }

        if (views[activeView] && views[activeView].onShow) {
            views[activeView].onShow();
        }
    }

    function init() {
        if (initialized) return;
        initialized = true;

        // Fetch PCM channel count from server before initializing modules
        // so FFT pipelines use the correct value from the start.
        fetch("/api/v1/status")
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.pcm_channels) pcmChannels = data.pcm_channels;
            })
            .catch(function () { /* keep default */ })
            .then(initModules);
    }

    document.addEventListener("DOMContentLoaded", init);

    // -- Public API --

    return {
        registerView: registerView,
        registerGlobalConsumer: registerGlobalConsumer,
        notifyGlobalConsumers: dispatchToGlobalConsumers,
        connectWebSocket: connectWebSocket,
        cssVar: cssVar,
        setText: setText,
        cpuColor: cpuColor,
        cpuColorRaw: cpuColorRaw,
        tempColor: tempColor,
        tempColorRaw: tempColorRaw,
        tempLevelHyst: tempLevelHyst,
        memColor: memColor,
        memColorRaw: memColorRaw,
        dspLoadColor: dspLoadColor,
        dspLoadColorRaw: dspLoadColorRaw,
        setGauge: setGauge,
        splColor: splColor,
        splColorRaw: splColorRaw,
        switchView: switchView,
        scenario: scenario,
        get pcmChannels() { return pcmChannels; },
    };

})();
