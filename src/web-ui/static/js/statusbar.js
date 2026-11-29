/**
 * D-020 Web UI -- Persistent status bar module (US-051).
 *
 * Unlike view modules, this runs on ALL tabs. It registers as a global
 * consumer of WebSocket data rather than using view lifecycle hooks.
 *
 * Data sources (no new endpoints):
 *   /ws/monitoring  -> onMonitoring(): mini meters, DSP state, clip
 *   /ws/system      -> onSystem(): temp, CPU, quantum, xruns (PW), mode (GM)
 *   /ws/measurement -> onMeasurement(): progress bar, step label, ABORT visibility
 */

"use strict";

(function () {

    // -- Constants --

    var DB_MIN = -60;
    var DB_MAX = 0;
    var PEAK_HOLD_MS = 2000;        // US-081: 2-second peak hold
    var PEAK_DECAY_DB_PER_S = 20;   // F-123: 20 dB/s decay after hold
    var CLIP_THRESHOLD_DB = -0.5;

    // -- Canvas contexts for mini meters --

    var canvases = {
        main: null,
        app: null,
        dspout: null,
        physin: null
    };

    // -- Per-channel state --

    var captureState = [];
    var playbackState = [];
    var physinState = [];

    var i;
    for (i = 0; i < 8; i++) {
        captureState.push({ rms: -120, peak: -120, peakHold: -120, peakHoldTime: 0, clipLatched: false });
        playbackState.push({ rms: -120, peak: -120, peakHold: -120, peakHoldTime: 0, clipLatched: false });
        physinState.push({ rms: -120, peak: -120, peakHold: -120, peakHoldTime: 0, clipLatched: false });
    }

    // -- Group rendering configs (colors resolved from CSS vars at init) --

    var groups = {
        main:   { channels: [0, 1],                   stateArr: captureState,  barW: 7, gap: 2, color: null },
        app:    { channels: [2, 3, 4, 5, 6, 7],       stateArr: captureState,  barW: 5, gap: 1, color: null },
        dspout: { channels: [0, 1, 2, 3, 4, 5, 6, 7], stateArr: playbackState, barW: 5, gap: 1, color: null },
        physin: { channels: [0, 1, 2, 3, 4, 5, 6, 7], stateArr: physinState,   barW: 5, gap: 1, color: null }
    };

    // F-138: Use --group-* tokens consistently (matches dashboard + graph view).
    function initGroupColors() {
        var cv = PiAudio.cssVar;
        groups.main.color   = cv("--group-main");
        groups.app.color    = cv("--group-app");
        groups.dspout.color = cv("--group-dsp");
        groups.physin.color = cv("--group-hw");
    }

    var animating = false;

    // -- Graph clock staleness + deterministic timing (US-077) --

    var prevGraphPos = 0;
    var prevGraphNsec = 0;
    // Monotonic audio clock (ms) — seeded once from performance.now(),
    // then advanced exclusively by PW graph clock nsec deltas (D-044).
    var audioClockMs = performance.now();

    // -- Measurement state tracking --

    var ACTIVE_MEASUREMENT_STATES = ["setup", "gain_cal", "measuring", "filter_gen", "deploy", "verify"];

    // -- Thermal status (T-092-4) --
    var thermalPollCount = 0;
    var THERMAL_POLL_EVERY_N = 3;  // Poll every Nth onSystem call (~3s)

    // -- Panic button state --

    // F-439: MUTE closes the D-063 gate; there is no UNMUTE. "MUTED" shows
    // only when the server reports the gate closed ("open"/"closed"/"unknown").
    var gateState = "unknown";
    var isMeasuring = false;

    var PANIC_TITLE_MUTE = "Mute all outputs now (closes the audio gate)";
    var PANIC_TITLE_MUTED = "All outputs muted: the audio gate is closed. " +
        "To play again, use OPEN GATE in the Audio Gate section.";
    var PANIC_TITLE_ABORT = "Emergency mute all outputs (or abort measurement)";
    // No answer to MUTE within this time counts as a failed mute (F-439 W1).
    var MUTE_TIMEOUT_MS = 10000;

    // -- Helpers --

    function dbToFraction(db) {
        if (db <= DB_MIN) return 0;
        if (db >= DB_MAX) return 1;
        return (db - DB_MIN) / (DB_MAX - DB_MIN);
    }

    // F-138: Group color is primary fill; warning/danger only near clip.
    function barColor(peakDb, groupColor) {
        if (peakDb >= CLIP_THRESHOLD_DB) return PiAudio.cssVar("--danger");
        if (peakDb >= -6) return PiAudio.cssVar("--warning");
        return groupColor || PiAudio.cssVar("--safe");
    }

    // F-135: Mini meters show RMS for bar height (D-047), peak for hold line.
    function updateChannel(state, rms, peak, now) {
        state.rms = rms;
        state.peak = peak;
        // F-123: Peak hold with decay-aware re-capture (matches dashboard.js).
        if (peak >= state.peakHold) {
            state.peakHold = peak;
            state.peakHoldTime = now;
        } else {
            var holdAge = now - state.peakHoldTime;
            if (holdAge > PEAK_HOLD_MS) {
                var decayed = state.peakHold - PEAK_DECAY_DB_PER_S * ((holdAge - PEAK_HOLD_MS) / 1000);
                // F-112: Only re-capture if signal present (above DB_MIN).
                if (peak > DB_MIN && peak > decayed) {
                    state.peakHold = peak;
                    state.peakHoldTime = now;
                }
            }
        }
        // US-081: Latching clip
        if (peak >= CLIP_THRESHOLD_DB) {
            state.clipLatched = true;
        }
    }

    // -- Mini meter canvas rendering --

    function renderGroup(groupKey, now) {
        var g = groups[groupKey];
        var ctx = canvases[groupKey];
        if (!ctx) return;

        var cvs = ctx.canvas;
        var h = cvs.height;
        var totalW = cvs.width;

        // Fill background (avoids flash from clearRect on some compositors)
        ctx.fillStyle = "#131221";
        ctx.fillRect(0, 0, totalW, h);

        var x = 0;
        for (var j = 0; j < g.channels.length; j++) {
            var ch = g.channels[j];
            var state = g.stateArr[ch];
            // F-135: bar height from RMS (D-047), color from peak
            var rms = state.rms !== undefined ? state.rms : state.peak;
            var peak = state.peak;
            var frac = dbToFraction(rms);
            var fillH = Math.round(frac * h);

            if (fillH > 0) {
                ctx.fillStyle = barColor(peak, g.color);
                ctx.fillRect(x, h - fillH, g.barW, fillH);
            }

            // US-081: Latching clip — stays until cleared
            if (state.clipLatched) {
                ctx.fillStyle = "rgba(255, 23, 68, 0.6)";
                ctx.fillRect(x, 0, g.barW, h);
            }

            // Peak hold indicator (1px white line) with decay (F-123)
            var holdDb = state.peakHold;
            var holdAge = now - state.peakHoldTime;
            if (holdAge > PEAK_HOLD_MS) {
                var decayS = (holdAge - PEAK_HOLD_MS) / 1000;
                holdDb = state.peakHold - PEAK_DECAY_DB_PER_S * decayS;
            }
            var holdFrac = dbToFraction(holdDb);
            if (holdFrac > 0) {
                var holdY = h - Math.round(holdFrac * h);
                ctx.fillStyle = "rgba(255, 255, 255, 0.8)";
                ctx.fillRect(x, holdY, g.barW, 1);
            }

            x += g.barW + g.gap;
        }
    }

    function renderMeters() {
        if (!animating) return;
        // US-077: use audio clock for peak hold / clip latch decay
        var now = audioClockMs;

        renderGroup("main", now);
        renderGroup("app", now);
        renderGroup("dspout", now);
        renderGroup("physin", now);

        requestAnimationFrame(renderMeters);
    }

    // -- Data handlers --

    function onMonitoring(data) {
        // US-077: staleness detection — skip if graph clock pos unchanged
        // F-103: pos=0 means no level-bridge data — skip to avoid flash.
        var pos = data.pos || 0;
        var nsec = data.nsec || 0;
        if (pos === 0 && prevGraphPos > 0) {
            return; // no graph clock data, keep previous meter state
        }
        if (pos > 0 && pos === prevGraphPos) {
            return; // same snapshot, skip meter update
        }
        // Advance audio clock by PW nsec delta (D-044: PW clock only).
        // F-112: Clamp delta to 1s to prevent peak-hold expiry on reconnect.
        if (nsec > 0 && prevGraphNsec > 0 && nsec > prevGraphNsec) {
            var deltaNsec = nsec - prevGraphNsec;
            if (deltaNsec > 1e9) deltaNsec = 1e9;
            audioClockMs += deltaNsec / 1e6;
        }
        prevGraphPos = pos;
        prevGraphNsec = nsec;

        // Update per-channel peak state for mini meters
        var now = audioClockMs;
        for (var ch = 0; ch < 8; ch++) {
            updateChannel(captureState[ch], data.capture_rms[ch], data.capture_peak[ch], now);
            updateChannel(playbackState[ch], data.playback_rms[ch], data.playback_peak[ch], now);
        }
        if (data.usbstreamer_peak) {
            for (var pch = 0; pch < 8; pch++) {
                updateChannel(physinState[pch], data.usbstreamer_rms[pch], data.usbstreamer_peak[pch], now);
            }
        }

        // DSP / filter-chain state (D-040: from FilterChainCollector via GM)
        var cdsp = data.camilladsp;
        var dspState = cdsp.state.toLowerCase();
        var dspOk = dspState === "running";
        var dspWarn = dspState === "degraded";
        var dspText = dspOk ? "Run" : dspWarn ? "Deg" : cdsp.state;
        PiAudio.setText("sb-dsp-state", dspText,
            dspOk ? "c-safe" : dspWarn ? "c-warning" : "c-danger");

        // Links: actual/desired (F-044: replaces percentage display)
        // F-088: fallback shows em-dash — buffer_level is hardcoded 0 when GM disconnected.
        var linksText = (cdsp.gm_links_actual != null)
            ? cdsp.gm_links_actual + "/" + cdsp.gm_links_desired
            : "\u2014";
        PiAudio.setText("sb-buf", linksText,
            cdsp.gm_links_actual != null ? null : "c-grey");

        // F-136: Clip count — aggregate latched clips from client-side
        // peak detection across all meter groups (capture + playback + physin).
        var clipCount = 0;
        for (var ci = 0; ci < 8; ci++) {
            if (captureState[ci].clipLatched) clipCount++;
            if (playbackState[ci].clipLatched) clipCount++;
            if (physinState[ci].clipLatched) clipCount++;
        }
        PiAudio.setText("sb-clip", String(clipCount),
            clipCount > 0 ? "c-danger" : "c-safe");
    }

    var sbTempLevel = 0;  // UX: temperature colour hysteresis state

    function onSystem(data) {
        // F-608 O3 (app.js): /ws/system lost, so the gate state is unknown;
        // MUTE then runs the real mute. The rest keeps its last values.
        if (data.stale) {
            if (gateState !== "unknown") {
                gateState = "unknown";
                updatePanicButton();
            }
            updateLimiterChips(null);  // state 7: can't be read
            return;
        }
        // Temperature gauge (scale 40-90°C to 0-100%)
        var temp = data.cpu.temperature;
        var tempPct = Math.min(100, Math.max(0, (temp - 40) / 50 * 100));
        sbTempLevel = PiAudio.tempLevelHyst(temp, sbTempLevel);
        PiAudio.setGauge("sb-temp-gauge",
            tempPct,
            Math.round(temp) + "\u00b0C",
            ["var(--safe)", "var(--warning)", "var(--danger)"][sbTempLevel]);

        // CPU usage gauge (normalize total to per-core average)
        var cpuTotal = data.cpu.total_percent;
        var cpuCores = data.cpu.per_core.length || 4;
        var cpuPct = Math.min(100, cpuTotal / cpuCores);
        PiAudio.setGauge("sb-cpu-gauge",
            cpuPct,
            Math.round(cpuPct) + "%",
            PiAudio.cpuColorRaw(cpuPct));

        // F-088: PipeWire metadata is fallback when GM unreachable.
        // Show dimmed values to indicate these are defaults, not live data.
        var pwConnected = data.pipewire.pw_connected !== false;

        // Quantum
        if (pwConnected) {
            PiAudio.setText("sb-quantum", String(data.pipewire.quantum));
        } else {
            PiAudio.setText("sb-quantum", "\u2014", "no-data");
        }

        // Sample rate (ENH-001)
        if (pwConnected) {
            var rate = data.pipewire.sample_rate;
            var rateText = rate >= 1000 ? (rate / 1000) + "k" : String(rate);
            PiAudio.setText("sb-rate", rateText);
        } else {
            PiAudio.setText("sb-rate", "\u2014", "no-data");
        }

        // Xrun count (from PipeWireCollector via /ws/system — pw-cli data)
        // F-136: show em-dash when xrun data unavailable (null = unknown).
        // Three-tier coloring per UX spec: green=0, yellow=1-5, red>5
        var xruns = data.camilladsp.xruns;
        var xrunEl = document.getElementById("sb-xruns");
        if (xruns != null && pwConnected) {
            PiAudio.setText("sb-xruns", String(xruns),
                xruns > 5 ? "c-danger" : xruns > 0 ? "c-warning" : "c-safe");
            if (xrunEl) xrunEl.title = "";
        } else {
            PiAudio.setText("sb-xruns", "\u2014", "c-grey");
            // F-549: GM no longer polls pw-dump; the event-based dropout
            // count (PipeWire profiler) is the follow-up.
            if (xrunEl) xrunEl.title = "dropout count: see follow-up";
        }

        // FIFO status (promoted from health bar).
        // F-549 (UX): PipeWire's AUDIO thread (data-loop.0) is the one that
        // must be SCHED_FIFO 88; the main thread and GraphManager are TS by
        // design. Green only if FIFO and >= 88; red if found but not FIFO or
        // below 88; grey "--" if unreadable (never "0/0", never red).
        var sched = data.pipewire.scheduling;
        var fifoEl = document.getElementById("sb-fifo");
        var gmText = sched.graphmgr_policy === "SCHED_FIFO"
            ? "FIFO " + sched.graphmgr_priority : "TS";
        // GM is control plane, TS by design (F-549): neutral grey, never
        // red/amber, never shown as "0".
        PiAudio.setText("sb-fifo-gm", gmText, "c-grey");
        if (sched.pipewire_found === false) {
            PiAudio.setText("sb-fifo", "--", "c-grey");
            if (fifoEl) fifoEl.title = "PipeWire audio thread not found";
        } else {
            var pwOk = sched.pipewire_policy === "SCHED_FIFO" &&
                sched.pipewire_priority >= 88;
            PiAudio.setText("sb-fifo", String(sched.pipewire_priority),
                pwOk ? "c-safe" : "c-danger");
            if (fifoEl) fifoEl.title =
                "PipeWire audio thread (data-loop.0): SCHED_FIFO 88 expected" +
                " (now " + sched.pipewire_policy + " " + sched.pipewire_priority + ")" +
                "; GraphManager: " + gmText;
        }

        // Memory gauge
        var mem = data.memory;
        var memPct = (mem.used_mb / mem.total_mb) * 100;
        PiAudio.setGauge("sb-mem-gauge",
            memPct,
            memPct.toFixed(0) + "%",
            PiAudio.memColorRaw(memPct));

        // Uptime (promoted from health bar)
        if (data.uptime_seconds != null) {
            var secs = data.uptime_seconds;
            var h = Math.floor(secs / 3600);
            var m = Math.floor((secs % 3600) / 60);
            var uptext = h > 0 ? h + "h" + (m < 10 ? "0" : "") + m + "m" : m + "m";
            PiAudio.setText("sb-uptime", uptext);
        }

        // Mode badge (from GraphManager via FilterChainCollector)
        var modeEl = document.getElementById("sb-mode");
        if (modeEl) {
            var modeLower = data.mode.toLowerCase();
            currentModeFromWs = modeLower;
            modeEl.textContent = data.mode.toUpperCase();
            modeEl.classList.remove("c-grey");
            // Apply mode-specific badge color class
            modeEl.classList.remove("sb-mode-badge--dj", "sb-mode-badge--live",
                "sb-mode-badge--standby", "sb-mode-badge--measurement");
            if (modeLower === "dj") modeEl.classList.add("sb-mode-badge--dj");
            else if (modeLower === "live") modeEl.classList.add("sb-mode-badge--live");
            else if (modeLower === "standby") modeEl.classList.add("sb-mode-badge--standby");
            else if (modeLower === "measurement") modeEl.classList.add("sb-mode-badge--measurement");
            // F-161: Disable badge click when in measurement mode
            modeEl.title = modeLower === "measurement"
                ? "Mode managed by measurement session"
                : "Click to switch mode";
        }

        // F-072: Safety alerts from GraphManager (watchdog + gain integrity)
        if (data.safety_alerts) {
            updateSafetyAlert(data.safety_alerts);
        }

        // T-092-4: Poll thermal status every Nth system tick (~3s)
        thermalPollCount++;
        if (thermalPollCount >= THERMAL_POLL_EVERY_N) {
            thermalPollCount = 0;
            thermalPollSb();
        }

        // UX r2 b8717e63: per-speaker limiter chips.
        updateLimiterChips(data.limiter);
        // D-123: the fat no-power-data warning (and override marks).
        updateLimiterNotices(data.limiter);

        // Sync gate state from server (F-040, F-439)
        var newGate = (data.gate && data.gate.state) || "unknown";
        if (newGate !== gateState) {
            gateState = newGate;
            updatePanicButton();
        }
    }

    // -- Limiter chips (UX r2 b8717e63; states from app/limiter_indicators.py) --

    var LIM_CHIPS = ["L", "R", "S1", "S2"];
    var LIM_UNKNOWN_WORDS = "Limiter state can't be read.";
    var LIM_CLASS = {
        peak: "c-danger", missing: "c-danger", mismatch: "c-danger",
        failsafe: "c-warning", override: "c-warning", normal: "c-grey", unknown: "c-grey"
    };

    function limChipText(chip, c) {
        switch (c.state) {
            case "peak": return chip + " PEAK " + c.count;
            case "missing": return chip + " \u2715";
            case "mismatch": return chip + " \u2260";
            case "failsafe": return chip + " \u2193";  // UX 9d38c226 (b)
            case "override": return chip + " \u270e";  // D-123: user override
            case "normal": return chip;
            default: return chip + " ?";
        }
    }

    function updateLimiterChips(limiter) {
        var chips = (limiter && limiter.chips) || {};
        for (var i = 0; i < LIM_CHIPS.length; i++) {
            var chip = LIM_CHIPS[i];
            var el = document.getElementById("sb-lim-" + chip);
            if (!el) continue;
            var c = chips[chip] || { state: "unknown", count: 0, words: LIM_UNKNOWN_WORDS };
            if (!LIM_CLASS[c.state]) c = { state: "unknown", count: 0, words: LIM_UNKNOWN_WORDS };
            var key = c.state + "|" + c.count + "|" + c.words;
            if (el._limKey === key) continue;
            el._limKey = key;
            el.textContent = limChipText(chip, c);
            el.title = c.words;
            el.setAttribute("aria-label", c.words);
            el.setAttribute("data-state", c.state);
            el.className = "sb-lim-chip " + LIM_CLASS[c.state] +
                (c.state === "peak" ? " lim-peak" : "");
        }
    }

    // D-123 (owner): "For speakers without data, I want a fat warning".
    function updateLimiterNotices(limiter) {
        var el = document.getElementById("sb-lim-notice");
        if (!el) return;
        var notices = (limiter && limiter.notices) || [];
        var nodata = notices.filter(function (n) { return n.kind === "no_power_data"; });
        var key = notices.map(function (n) { return n.text; }).join("|");
        if (el._limKey === key) return;
        el._limKey = key;
        if (!nodata.length) {
            el.classList.add("hidden");
            el.textContent = "";
            el.title = "";
            return;
        }
        var names = nodata.map(function (n) { return n.speaker + " (" + n.chips.join(" ") + ")"; });
        el.textContent = "\u26a0 NO POWER DATA: " + names.join(", ") +
            " \u2014 limiter at the safe floor, PA quieter";
        el.title = nodata.map(function (n) { return n.text; }).join("\n");
        el.setAttribute("aria-label", el.title);
        el.classList.remove("hidden");
    }

    function onLimiterChipClick(ev) {
        var el = ev.currentTarget;
        // Only a PEAK chip acts: it acknowledges the backstop hits. Read-only
        // otherwise (no gain, gate or limiter change).
        if (el.getAttribute("data-state") !== "peak") return;
        fetch("/api/v1/limiter/backstop/clear", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ chip: el.getAttribute("data-chip") })
        }).catch(function () {});
    }

    function updateSafetyAlert(alerts) {
        var el = document.getElementById("sb-safety-alert");
        var textEl = document.getElementById("sb-safety-text");
        if (!el || !textEl) return;

        var gmConnected = alerts.gm_connected;
        var watchdogLatched = alerts.watchdog_latched;
        var gainOk = alerts.gain_integrity_ok;
        var missingNodes = alerts.watchdog_missing_nodes || [];
        var gainViolations = alerts.gain_integrity_violations || [];

        // Always show the safety indicator
        el.classList.remove("hidden");

        if (!gmConnected) {
            // GM disconnected — unknown safety state
            PiAudio.setText("sb-safety-text", "?", "c-grey");
            el.title = "GraphManager disconnected — safety status unknown";
        } else if (watchdogLatched) {
            // Watchdog mute is ACTIVE — critical alert
            PiAudio.setText("sb-safety-text", "MUTED", "c-danger");
            el.title = "Watchdog safety mute ACTIVE — missing: " +
                missingNodes.join(", ");
        } else if (!gainOk) {
            // Gain integrity violation
            PiAudio.setText("sb-safety-text", "GAIN!", "c-danger");
            el.title = "Gain integrity violation: " +
                gainViolations.join("; ");
        } else {
            // All clear
            PiAudio.setText("sb-safety-text", "OK", "c-safe");
            el.title = "Safety checks passing";
        }
    }

    function thermalPollSb() {
        fetch("/api/v1/thermal/status")
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return;
                var el = document.getElementById("sb-thermal");
                if (!el) return;
                if (data.any_limit) {
                    PiAudio.setText("sb-thermal", "LIM", "c-danger");
                } else if (data.any_warning) {
                    PiAudio.setText("sb-thermal", "WARN", "c-warning");
                } else if (data.channels && data.channels.length > 0) {
                    // Show minimum headroom across channels
                    var minHr = null;
                    for (var i = 0; i < data.channels.length; i++) {
                        var hr = data.channels[i].headroom_db;
                        if (hr != null && (minHr == null || hr < minHr)) minHr = hr;
                    }
                    if (minHr != null) {
                        PiAudio.setText("sb-thermal", minHr.toFixed(0) + "dB", "c-safe");
                    } else {
                        PiAudio.setText("sb-thermal", "OK", "c-safe");
                    }
                } else {
                    PiAudio.setText("sb-thermal", "--", "c-grey");
                }
            })
            .catch(function () { /* silently retry next interval */ });
    }

    function onMeasurement(data) {
        var progressEl = document.getElementById("sb-measure-progress");
        if (!progressEl) return;

        var state = data.state;
        var wasActive = isMeasuring;
        isMeasuring = !!(state && ACTIVE_MEASUREMENT_STATES.indexOf(state) >= 0);

        // Update panic button when measurement state changes
        if (wasActive !== isMeasuring) {
            updatePanicButton();
        }

        // Measurement progress display
        if (isMeasuring) {
            progressEl.classList.remove("hidden");

            // Step label
            var stepText = "--";
            if (state === "setup") stepText = "Pre-flight";
            else if (state === "gain_cal") stepText = "Gain Cal";
            else if (state === "measuring") stepText = "Sweep";
            else if (state === "filter_gen") stepText = "Generating...";
            else if (state === "deploy") stepText = "Deploying...";
            else if (state === "verify") stepText = "Verifying...";

            // Add channel/position detail if available
            if (state === "gain_cal" && data.current_channel_idx != null && data.channels) {
                var ch = data.channels[data.current_channel_idx];
                if (ch) stepText = "Gain Cal " + ch.name;
            }
            if (state === "measuring" && data.current_position != null && data.positions != null) {
                stepText = "Sweep pos" + (data.current_position + 1);
            }

            PiAudio.setText("sb-measure-step", stepText);

            // Progress bar
            var pct = data.progress_pct != null ? data.progress_pct : 0;
            var barFill = document.getElementById("sb-measure-bar-fill");
            if (barFill) barFill.style.width = pct.toFixed(1) + "%";
            PiAudio.setText("sb-measure-pct", Math.round(pct) + "%");
        } else {
            progressEl.classList.add("hidden");
        }
    }

    // -- F-161: Mode switcher dropdown --

    var currentModeFromWs = "unknown";
    var modeSwitching = false;

    function openModeDropdown() {
        var dropdown = document.getElementById("sb-mode-dropdown");
        if (!dropdown) return;
        // Highlight current mode
        var opts = dropdown.querySelectorAll(".sb-mode-option");
        for (var i = 0; i < opts.length; i++) {
            opts[i].classList.remove("active");
            if (opts[i].getAttribute("data-mode") === currentModeFromWs) {
                opts[i].classList.add("active");
            }
        }
        dropdown.classList.remove("hidden");
    }

    function closeModeDropdown() {
        var dropdown = document.getElementById("sb-mode-dropdown");
        if (dropdown) dropdown.classList.add("hidden");
    }

    function onModeBadgeClick(e) {
        e.stopPropagation();
        if (modeSwitching) return;
        var dropdown = document.getElementById("sb-mode-dropdown");
        if (dropdown && !dropdown.classList.contains("hidden")) {
            closeModeDropdown();
        } else {
            openModeDropdown();
        }
    }

    function onModeOptionClick(e) {
        var target = e.target.getAttribute("data-mode");
        if (!target || target === currentModeFromWs || modeSwitching) return;
        modeSwitching = true;
        var opts = document.querySelectorAll(".sb-mode-option");
        for (var i = 0; i < opts.length; i++) opts[i].classList.add("switching");
        fetch("/api/v1/test-tool/restore-mode", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mode: target }),
        })
            .then(function (res) {
                if (!res.ok) throw new Error("Mode switch failed: " + res.status);
                return res.json();
            })
            .then(function () {
                closeModeDropdown();
            })
            .catch(function (err) {
                var badge = document.getElementById("sb-mode");
                if (badge) {
                    badge.style.outline = "2px solid red";
                    setTimeout(function () { badge.style.outline = ""; }, 1500);
                }
            })
            .finally(function () {
                modeSwitching = false;
                var opts2 = document.querySelectorAll(".sb-mode-option");
                for (var j = 0; j < opts2.length; j++) opts2[j].classList.remove("switching");
            });
    }

    // -- Panic button (MUTE / ABORT) --

    function updatePanicButton() {
        var btn = document.getElementById("sb-panic-btn");
        if (!btn) return;

        btn.classList.remove("muted", "aborting");

        if (isMeasuring) {
            btn.textContent = "ABORT";
            btn.classList.add("aborting");
            btn.title = PANIC_TITLE_ABORT;
        } else if (gateState === "closed") {
            btn.textContent = "MUTED";
            btn.classList.add("muted");
            btn.title = PANIC_TITLE_MUTED;
        } else {
            btn.textContent = "MUTE";
            btn.title = PANIC_TITLE_MUTE;
        }
    }

    function flashPanicError() {
        var btn = document.getElementById("sb-panic-btn");
        if (!btn) return;
        btn.classList.add("error");
        setTimeout(function () { btn.classList.remove("error"); }, 1500);
    }

    // F-439 W1: tell the gate banner (gate-banner.js) how a mute went.
    function reportMute(ok) {
        document.dispatchEvent(new CustomEvent("pi-audio-mute",
            { detail: { ok: ok } }));
    }

    function muteFailed() {
        flashPanicError();
        reportMute(false);
        gateState = "unknown";  // never MUTED after a failed mute
        updatePanicButton();
    }

    function onPanicClick() {
        if (isMeasuring) {
            // Abort measurement
            fetch("/api/v1/measurement/abort", { method: "POST" })
                .catch(function () { flashPanicError(); });
        } else if (gateState === "closed") {
            // Muted: the way back is OPEN GATE in the Config tab.
            PiAudio.switchView("config");
            var gateSection = document.getElementById("cfg-audio-gate");
            if (gateSection) gateSection.scrollIntoView({ block: "start" });
        } else {
            // Mute = close the gate, no confirmation (also when unknown).
            // F-439 W1: any failure (502 close_gate_failed / mute_unverified,
            // network error, timeout) leaves MUTE and the MUTE FAILED banner.
            var ctl = new AbortController();
            var timer = setTimeout(function () { ctl.abort(); }, MUTE_TIMEOUT_MS);
            fetch("/api/v1/audio/mute", { method: "POST", signal: ctl.signal })
                .then(function (res) {
                    clearTimeout(timer);
                    if (!res.ok) { muteFailed(); return; }
                    reportMute(true);
                    gateState = "closed";
                    updatePanicButton();
                })
                .catch(function () { clearTimeout(timer); muteFailed(); });
        }
    }

    // -- Initialization --

    function init() {
        initGroupColors();
        // Get canvas 2D contexts for mini meters
        var mainCanvas = document.getElementById("sb-mini-main");
        var appCanvas = document.getElementById("sb-mini-app");
        var dspoutCanvas = document.getElementById("sb-mini-dspout");
        var physinCanvas = document.getElementById("sb-mini-physin");

        if (mainCanvas) canvases.main = mainCanvas.getContext("2d");
        if (appCanvas) canvases.app = appCanvas.getContext("2d");
        if (dspoutCanvas) canvases.dspout = dspoutCanvas.getContext("2d");
        if (physinCanvas) canvases.physin = physinCanvas.getContext("2d");

        // Bind panic button (MUTE / ABORT)
        var panicBtn = document.getElementById("sb-panic-btn");
        if (panicBtn) {
            panicBtn.addEventListener("click", onPanicClick);
        }

        // F-161: Mode switcher — click badge to open dropdown
        var modeBadge = document.getElementById("sb-mode");
        if (modeBadge) {
            modeBadge.addEventListener("click", onModeBadgeClick);
        }
        var modeDropdown = document.getElementById("sb-mode-dropdown");
        if (modeDropdown) {
            var modeOpts = modeDropdown.querySelectorAll(".sb-mode-option");
            for (var mi = 0; mi < modeOpts.length; mi++) {
                modeOpts[mi].addEventListener("click", onModeOptionClick);
            }
        }
        // Close dropdown on outside click
        document.addEventListener("click", function (e) {
            var dropdown = document.getElementById("sb-mode-dropdown");
            if (!dropdown || dropdown.classList.contains("hidden")) return;
            var anchor = document.querySelector(".sb-anchor");
            if (anchor && !anchor.contains(e.target)) {
                closeModeDropdown();
            }
        });

        // F-129: Listen for clip clear events from dashboard meters
        document.addEventListener("clipclear", function (e) {
            var src = e.detail.source;
            var ch = e.detail.channel;
            var arr = src === "playback" ? playbackState
                : src === "physin" ? physinState
                : captureState;
            if (arr[ch]) arr[ch].clipLatched = false;
        });

        for (var li = 0; li < LIM_CHIPS.length; li++) {
            var limEl = document.getElementById("sb-lim-" + LIM_CHIPS[li]);
            if (limEl) limEl.addEventListener("click", onLimiterChipClick);
        }

        // F-136: Click sb-clip to clear all latched clips
        var clipEl = document.getElementById("sb-clip");
        if (clipEl) {
            clipEl.style.cursor = "pointer";
            clipEl.title = "Click to reset clip indicators";
            clipEl.addEventListener("click", function () {
                for (var ci = 0; ci < 8; ci++) {
                    captureState[ci].clipLatched = false;
                    playbackState[ci].clipLatched = false;
                    physinState[ci].clipLatched = false;
                }
            });
        }

        // Start render loop
        animating = true;
        requestAnimationFrame(renderMeters);
    }

    // -- Register as global consumer --

    PiAudio.registerGlobalConsumer("statusbar", {
        init: init,
        onMonitoring: onMonitoring,
        onSystem: onSystem,
        onMeasurement: onMeasurement
    });

})();
