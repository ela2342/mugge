/**
 * D-020 Web UI — Config view module.
 *
 * Displays and controls:
 *   - Per-channel gain (Mult values) for the four filter-chain gain nodes
 *   - PipeWire quantum selector (runtime change via pw-metadata)
 *   - Filter-chain node info (read-only)
 *
 * Data is fetched via REST (GET /api/v1/config) on view show, not via
 * WebSocket, since config changes are infrequent and user-initiated.
 *
 * Safety:
 *   - D-009: Mult hard cap at 1.0 (0 dB) enforced server-side.
 *   - UI soft cap: slider max at 0.1 (-20 dB) by default.
 *   - Quantum changes show a warning about audio path impact.
 *   - F-439: a non-zero gain needs the D-063 gate open.  A refusal (409)
 *     re-reads the gains from the server so the sliders show what is
 *     really applied; the text is chosen by HTTP status and reason code.
 */

"use strict";

(function () {

    var GAIN_NODES = [
        "gain_left_hp",
        "gain_right_hp",
        "gain_sub1_lp",
        "gain_sub2_lp",
        "gain_hp_l",
        "gain_hp_r",
        "gain_iem_l",
        "gain_iem_r"
    ];

    // Slider range: 0.0 to 0.1 (soft cap -20 dB).
    // The server enforces hard cap at Mult 1.0.
    var SLIDER_MIN = 0.0;
    var SLIDER_MAX = 0.1;
    var SLIDER_STEP = 0.0001;

    var currentGains = {};   // { node_name: mult } — last fetched from server
    var pendingGains = {};   // { node_name: mult } — slider positions (unsaved)
    var currentQuantum = null;
    var currentSampleRate = 48000;
    var dirty = false;

    // F-439 refusal texts (UX f05b5f4a, 9c7109b4).
    var GATE_REFUSED_TEXT = {
        // F-609 (UX r1 0fa7ae34 section 3).
        gate_closed: ["Not applied: outputs are muted, so no gain was " +
            "changed. Apply the venue levels first.", "c-warning"],
        gate_unknown: ["Not applied: the output state could not be checked, " +
            "so no gain was changed. Try again; if this keeps happening, check " +
            "that the audio services are running.", "c-danger"]
    };
    var GATE_REFUSED_DEFAULT = ["Not applied: outputs are not confirmed " +
        "playing, so no gain was changed.", "c-warning"];
    var INVALID_GAIN_TEXT = "Not applied: invalid gain value, so no gain was changed.";

    // -- Helpers --

    function multToDb(mult) {
        if (mult <= 0) return "-INF";
        var db = 20 * Math.log10(mult);
        if (db <= -100) return "-INF";
        return db.toFixed(1);
    }

    function setStatus(id, text, cssClass) {
        var el = document.getElementById(id);
        if (!el) return;
        el.textContent = text;
        el.className = cssClass ? ("cfg-status " + cssClass) : "cfg-status";
    }

    function updateDirtyState() {
        dirty = false;
        for (var i = 0; i < GAIN_NODES.length; i++) {
            var name = GAIN_NODES[i];
            if (pendingGains[name] !== currentGains[name]) {
                dirty = true;
                break;
            }
        }
        var applyBtn = document.getElementById("cfg-gain-apply");
        var resetBtn = document.getElementById("cfg-gain-reset");
        if (applyBtn) applyBtn.disabled = !dirty;
        if (resetBtn) resetBtn.disabled = !dirty;
    }

    // -- Gain slider builder --

    function buildGainSliders(gains) {
        var list = document.getElementById("cfg-gain-list");
        if (!list) return;
        list.innerHTML = "";

        for (var i = 0; i < GAIN_NODES.length; i++) {
            var name = GAIN_NODES[i];
            var info = gains[name] || {};
            var mult = info.mult != null ? info.mult : 0.001;
            var label = info.label || name;
            var found = info.found !== false;

            currentGains[name] = mult;
            pendingGains[name] = mult;

            var row = document.createElement("div");
            row.className = "cfg-gain-row";
            if (!found) row.classList.add("cfg-gain-missing");

            var labelEl = document.createElement("span");
            labelEl.className = "cfg-gain-label";
            labelEl.textContent = label;

            var sliderRow = document.createElement("div");
            sliderRow.className = "cfg-slider-row";

            var slider = document.createElement("input");
            slider.type = "range";
            slider.className = "cfg-slider";
            slider.id = "cfg-gain-" + name;
            slider.min = String(SLIDER_MIN);
            slider.max = String(SLIDER_MAX);
            slider.step = String(SLIDER_STEP);
            slider.value = String(Math.min(mult, SLIDER_MAX));
            slider.disabled = !found;

            var valueEl = document.createElement("span");
            valueEl.className = "cfg-slider-value";
            valueEl.id = "cfg-gain-value-" + name;
            valueEl.textContent = multToDb(mult) + " dB";

            // Closure for event handler
            (function (nodeName, sliderEl, valueDisplay) {
                sliderEl.addEventListener("input", function () {
                    var val = parseFloat(sliderEl.value);
                    pendingGains[nodeName] = val;
                    valueDisplay.textContent = multToDb(val) + " dB";
                    updateDirtyState();
                });
            })(name, slider, valueEl);

            sliderRow.appendChild(slider);
            sliderRow.appendChild(valueEl);

            row.appendChild(labelEl);
            row.appendChild(sliderRow);
            list.appendChild(row);
        }

        updateDirtyState();
    }

    // -- Quantum buttons --

    function updateQuantumButtons(quantum, sampleRate) {
        currentQuantum = quantum;
        if (sampleRate) currentSampleRate = sampleRate;
        var btns = document.querySelectorAll(".cfg-quantum-btn");
        for (var i = 0; i < btns.length; i++) {
            var q = parseInt(btns[i].getAttribute("data-q"), 10);
            btns[i].classList.toggle("active", q === quantum);
        }
        // Update latency display using actual sample rate
        var latencyEl = document.getElementById("cfg-quantum-latency");
        if (latencyEl && quantum) {
            var rate = currentSampleRate || 48000;
            var ms = (quantum / rate * 1000).toFixed(1);
            var rateKhz = (rate / 1000).toFixed(0);
            latencyEl.textContent = "Latency: " + ms + " ms at " + rateKhz + " kHz";
        }
    }

    // -- Filter chain info --

    function updateFilterInfo(info) {
        PiAudio.setText("cfg-fc-node", info.node_name || "--");
        PiAudio.setText("cfg-fc-id", info.node_id != null ? String(info.node_id) : "--");
        PiAudio.setText("cfg-fc-desc", info.description || "--");
    }

    // -- API calls --

    function getConfig() {
        return fetch("/api/v1/config")
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) {
                buildGainSliders(data.gains || {});
                updateQuantumButtons(data.quantum, data.sample_rate);
                updateFilterInfo(data.filter_chain || {});
                return data;
            });
    }

    function fetchConfig() {
        getConfig()
            .then(function () {
                setStatus("cfg-gain-status", "", "");
            })
            .catch(function (err) {
                // UX (WS-A): unreadable gains show "-- dB", never a stale value.
                setGainsUnknown();
                setStatus("cfg-gain-status", "Failed to load config: " + err.message, "c-danger");
            });
    }

    // F-439: the applied gains are not known — show "--", disable the
    // sliders until a readback succeeds (buildGainSliders re-enables).
    function setGainsUnknown() {
        for (var i = 0; i < GAIN_NODES.length; i++) {
            var name = GAIN_NODES[i];
            var slider = document.getElementById("cfg-gain-" + name);
            var valueEl = document.getElementById("cfg-gain-value-" + name);
            if (slider) slider.disabled = true;
            if (valueEl) valueEl.textContent = "-- dB";
        }
        var applyBtn = document.getElementById("cfg-gain-apply");
        var resetBtn = document.getElementById("cfg-gain-reset");
        if (applyBtn) applyBtn.disabled = true;
        if (resetBtn) resetBtn.disabled = true;
    }

    // F-439: gate refusal — fresh readback first, THEN the text, so the
    // sliders match the server and the text is the last thing written.
    function onGateRefused(reason) {
        var text = GATE_REFUSED_TEXT[reason] || GATE_REFUSED_DEFAULT;
        getConfig()
            .catch(function () { setGainsUnknown(); })
            .then(function () {
                setStatus("cfg-gain-status", text[0], text[1]);
            });
    }

    function applyGains() {
        var payload = {};
        for (var i = 0; i < GAIN_NODES.length; i++) {
            var name = GAIN_NODES[i];
            if (pendingGains[name] !== currentGains[name]) {
                payload[name] = pendingGains[name];
            }
        }
        if (Object.keys(payload).length === 0) return;

        setStatus("cfg-gain-status", "Applying...", "c-warning");
        var applyBtn = document.getElementById("cfg-gain-apply");
        if (applyBtn) applyBtn.disabled = true;

        fetch("/api/v1/config/gain", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ gains: payload })
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; })
                    .then(function (data) { return { status: r.status, data: data }; });
            })
            .then(function (res) {
                var data = res.data || {};
                if (res.status === 409) {
                    onGateRefused(data.reason);
                    return;
                }
                if (res.status === 422) {
                    setStatus("cfg-gain-status", INVALID_GAIN_TEXT, "c-danger");
                    if (applyBtn) applyBtn.disabled = false;
                    return;
                }
                if (data.ok) {
                    // Update currentGains with applied values
                    for (var key in payload) {
                        currentGains[key] = payload[key];
                    }
                    updateDirtyState();
                    var msg = "Applied";
                    if (data.warnings) msg += " (warnings: " + data.warnings.join(", ") + ")";
                    setStatus("cfg-gain-status", msg, data.warnings ? "c-warning" : "c-safe");
                } else {
                    setStatus("cfg-gain-status", "Error: " + (data.error || "unknown"), "c-danger");
                    if (applyBtn) applyBtn.disabled = false;
                }
            })
            .catch(function (err) {
                setStatus("cfg-gain-status", "Request failed: " + err.message, "c-danger");
                if (applyBtn) applyBtn.disabled = false;
            });
    }

    function resetGains() {
        for (var i = 0; i < GAIN_NODES.length; i++) {
            var name = GAIN_NODES[i];
            pendingGains[name] = currentGains[name];
            var slider = document.getElementById("cfg-gain-" + name);
            var valueEl = document.getElementById("cfg-gain-value-" + name);
            if (slider) slider.value = String(Math.min(currentGains[name], SLIDER_MAX));
            if (valueEl) valueEl.textContent = multToDb(currentGains[name]) + " dB";
        }
        updateDirtyState();
        setStatus("cfg-gain-status", "", "");
    }

    function setQuantum(quantum) {
        setStatus("cfg-quantum-status", "Setting quantum to " + quantum + "...", "c-warning");

        fetch("/api/v1/config/quantum", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ quantum: quantum })
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.ok) {
                    updateQuantumButtons(data.quantum, currentSampleRate);
                    setStatus("cfg-quantum-status", "Quantum set to " + data.quantum, "c-safe");
                } else {
                    setStatus("cfg-quantum-status", "Error: " + (data.error || "unknown"), "c-danger");
                }
            })
            .catch(function (err) {
                setStatus("cfg-quantum-status", "Request failed: " + err.message, "c-danger");
            });
    }

    // -- Event binding --

    function bindEvents() {
        var applyBtn = document.getElementById("cfg-gain-apply");
        if (applyBtn) {
            applyBtn.addEventListener("click", applyGains);
        }

        var resetBtn = document.getElementById("cfg-gain-reset");
        if (resetBtn) {
            resetBtn.addEventListener("click", resetGains);
        }

        var qBtns = document.querySelectorAll(".cfg-quantum-btn");
        for (var i = 0; i < qBtns.length; i++) {
            qBtns[i].addEventListener("click", function () {
                var q = parseInt(this.getAttribute("data-q"), 10);
                if (q !== currentQuantum) {
                    var msg = "Change quantum from " + currentQuantum + " to " + q +
                        "? This affects all active audio paths and may cause audible glitches.";
                    if (window.confirm(msg)) {
                        setQuantum(q);
                    }
                }
            });
        }
    }

    // -- View lifecycle --

    function init() {
        bindEvents();
        // UX (WS-A, owner-found "UI doesn't refresh after venue load"): after a
        // venue load, Open/Close Gate, MUTE or a profile activation, re-read
        // the applied gains and rebuild the sliders. A MUTE that failed still
        // re-reads (the server state is what counts).
        document.addEventListener("pi-audio-gains-changed", fetchConfig);
        document.addEventListener("pi-audio-mute", fetchConfig);
    }

    function onShow() {
        fetchConfig();
    }

    // -- Register --

    PiAudio.registerView("config", {
        init: init,
        onShow: onShow,
        onHide: function () {}
    });

    // The gains go live AFTER the open_gate reply: GM writes the limiters,
    // reads them back, then ramps the venue gains (F-348 (e)+(f)), and only
    // then reports the gate open. So the read on "pi-audio-gains-changed"
    // can see mid-ramp values; re-read once more when the server's gate
    // state turns to "open" (CI 46395192296, test_venue_gate_e2e).
    var lastGateState = null;
    PiAudio.registerGlobalConsumer("config-gate-reread", {
        onSystem: function (data) {
            var gate = data && data.gate;
            var st = gate && gate.state;
            if (!st) return;
            if (st === "open" && lastGateState !== null && lastGateState !== "open") {
                fetchConfig();
            }
            lastGateState = st;
        }
    });

    PiAudio.registerGlobalConsumer("config-quantum", {
        onSystem: function (data) {
            var pw = data && data.pipewire;
            if (pw && pw.quantum) {
                updateQuantumButtons(pw.quantum, pw.sample_rate || currentSampleRate);
            }
        }
    });

})();
